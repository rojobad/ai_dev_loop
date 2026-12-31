"""F-01..04. Real scheduler attempts against private fakes only."""

import json
from datetime import UTC, datetime
from pathlib import Path
from textwrap import indent

import pytest
from tests.integration.test_phase25_3_sdk_recovery import _submit_sdk_run, _tick_until_kind
from tests.integration.test_phase30_1_usage_ingestion import _restart_tick
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.unit.scheduler.test_phase27_2_codex_implementer import (
    IMPLEMENTER_ID,
    _run_until,
    _submit,
    _tick,
)
from tests.unit.scheduler.test_phase27_4_implementer_timeout_retry import (
    _Clock,
    _drive_to_timeout,
    _InlineCodexBackend,
)
from tests.unit.scheduler.test_phase31_2_evidence import local, task, usage, write
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.scheduler.application.abort import SchedulerAbortService
from ai_dev_loop.scheduler.application.implementer_timeout_retry import ImplementerRetryService
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.token_usage_query import scheduler_usage
from ai_dev_loop.scheduler.application.usage_ingestion import settle_ingested_attempt_usage


def _with_rollouts(fake_clis, monkeypatch, tmp_path, role, totals):
    local(tmp_path, monkeypatch)
    executable = fake_clis["bin_dir"] / "codex"
    script = executable.read_text()
    marker = "child_sentinel = os.environ.get("
    padding = script.split(marker)[0].splitlines()[-1]
    assert not padding.strip()
    # Only this test's temporary CLI writes the fake provider-owned session.
    code = """
if ("IMPLEMENTER" if is_implementer else "REVIEW")==os.environ["ROLLOUT_ROLE"]:
    from datetime import UTC,datetime
    from pathlib import Path
    sid=os.environ["FAKE_CODEX_BOOTSTRAP_SESSION_ID"]
    path=Path(os.environ["CODEX_HOME"])/"sessions"/("rollout-synthetic-"+sid+".jsonl")
    value=json.loads(os.environ["TOTALS"])[counter]
    turn="turn-"+str(counter)
    print(json.dumps(dict(type="turn.started",**({"turn_id":turn} if os.environ.get("OPEN_FAILURE") or os.environ.get("EXPLICIT_TURN") else {}))),flush=True)
    if counter and os.environ.get("REPEAT_START"):
        print(json.dumps(dict(type="turn.started",turn_id="extra")),flush=True)
    if counter and os.environ.get("DUPLICATE_START"):
        print(json.dumps(dict(type="turn.started")),flush=True)
    new=not path.exists()
    with path.open("a") as out:
        stamps = []
        def emit(kind,**data):
            if counter==1 and os.environ.get("SILENT_FAILURE"):
                return
            if counter and os.environ.get("NO_MARKERS"):
                if kind=="event_msg" and data.get("type")=="task_started" and os.environ.get("GLOBAL_ONLY"):
                    data=dict(type="token_count",info=dict(total_token_usage=dict(input_tokens=130,output_tokens=0,total_tokens=130)))
                else:
                    return
            stamp=os.environ.get("ROLLOUT_TIMESTAMP") or datetime.now(UTC).isoformat()
            if counter==0 and os.environ.get("BOOTSTRAP_ROLLOUT_TIMESTAMP"):
                stamp=os.environ["BOOTSTRAP_ROLLOUT_TIMESTAMP"]
            stamps[:] = [stamp]
            print(json.dumps(dict(type=kind,payload=data,timestamp=stamp)),file=out)
        if counter and os.environ.get("BAD_SUFFIX"):
            out.write(os.environ["BAD_SUFFIX"])
        if new:
            emit("session_meta",id=sid)
        if counter==0 and os.environ.get("FOREIGN_BEFORE_BOOTSTRAP"):
            emit("event_msg",type="task_started",turn_id="foreign")
            emit("turn_context",turn_id="foreign",model="unrelated")
            emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=60,output_tokens=0,total_tokens=60)))
            emit("event_msg",type="task_complete",turn_id="foreign")
        if counter==0 and os.environ.get("UNMEASURED_FOREIGN_BEFORE_BOOTSTRAP"):
            emit("event_msg",type="task_started",turn_id="foreign")
            emit("turn_context",turn_id="foreign",model="unrelated")
            emit("event_msg",type="task_complete",turn_id="foreign")
        if counter==0 and os.environ.get("GLOBAL_BEFORE_BOOTSTRAP"):
            info=dict(total_token_usage=dict(input_tokens=60,output_tokens=0,total_tokens=60))
            if os.environ.get("GLOBAL_BEFORE_BOOTSTRAP_LAST"):
                info["last_token_usage"]=dict(input_tokens=60,output_tokens=0,total_tokens=60)
            emit("event_msg",type="token_count",info=info)
        if value==140 and (os.environ.get("FOREIGN_TASK") or os.environ.get("FOREIGN_MODEL")):
            emit("event_msg",type="task_started",turn_id="foreign")
            if os.environ.get("FOREIGN_MODEL"):
                emit("turn_context",turn_id="foreign",model="unrelated")
            emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=130,output_tokens=0,total_tokens=130)))
            emit("event_msg",type="task_complete",turn_id="foreign")
        if value==140 and os.environ.get("COUNTERLESS_FOREIGN_BEFORE"):
            emit("event_msg",type="task_started",turn_id="foreign")
            emit("turn_context",turn_id="foreign",model="unrelated")
            emit("event_msg",type="task_complete",turn_id="foreign")
        if value==140 and os.environ.get("QUOTA_OPTIONAL"):
            for snapshot in json.loads(os.environ["QUOTA_OPTIONAL"]):
                emit("event_msg",type="token_count",info=dict(total_token_usage=snapshot))
        if value==140 and os.environ.get("QUOTA_REPEAT"):
            for _ in range(2):
                emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=100,output_tokens=0,total_tokens=100)))
        if os.environ.get("ZERO_QUOTA") and (counter==0 or value==140):
            zeros=dict(input_tokens=0,output_tokens=0,total_tokens=0)
            for _ in range(2):
                emit("event_msg",type="token_count",info=dict(total_token_usage=zeros))
        if os.environ.get("EXTERNAL_BEFORE") and (counter==0 or value==140):
            emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=int(os.environ["EXTERNAL_BEFORE"]),output_tokens=0,total_tokens=int(os.environ["EXTERNAL_BEFORE"]))))
        if (counter and os.environ.get("EXTERNAL_DELTA")) or (counter==1 and os.environ.get("GLOBAL_BEFORE_FAILURE")):
            emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=130,output_tokens=0,total_tokens=130)))
        if os.environ.get("GLOBAL_GAP"):
            emit("event_msg",type="token_count",info=dict(total_token_usage=dict(input_tokens=130,output_tokens=0,total_tokens=130)))
        emit("event_msg",type="task_started",turn_id=turn)
        model="gpt-5.5" if is_implementer else "gpt-5.6-sol"
        if counter==0 and os.environ.get("BOOTSTRAP_WRONG_MODEL"):
            model="unrelated"
        emit("turn_context",turn_id=turn,model=model)
        emit("response_item",text="DO-NOT-COPY-THIS")
        if counter==2 and (os.environ.get("OPEN_FAILURE") or os.environ.get("RETRY_PREFIX")):
            prefix=json.loads(os.environ["RETRY_PREFIX_COUNTERS"]) if os.environ.get("RETRY_PREFIX_COUNTERS") else dict(input_tokens=150,output_tokens=0,total_tokens=150)
            emit("event_msg",type="token_count",info=dict(total_token_usage=prefix))
        open_second=counter==2 and os.environ.get("OPEN_SECOND")
        if not (counter==1 and os.environ.get("NO_TARGET") or counter==0 and os.environ.get("NO_BOOTSTRAP") or counter==2 and os.environ.get("NO_SUCCESSOR_COUNTERS")):
            endpoint=json.loads(os.environ["LOCAL_COUNTERS"])[counter] if os.environ.get("LOCAL_COUNTERS") else dict(input_tokens=value,output_tokens=0,total_tokens=value)
            if os.environ.get("DUP_FIRST"):
                emit("event_msg",type="token_count",info=dict(total_token_usage=json.loads(os.environ["DUP_FIRST"])[counter]))
            last=None
            if os.environ.get("GLOBAL_GAP"):
                last=dict(input_tokens=40,output_tokens=0,total_tokens=40)
            elif os.environ.get("LAST_USAGE") and (not os.environ.get("LAST_USAGE_COUNTER") or counter==int(os.environ["LAST_USAGE_COUNTER"])):
                last=dict(input_tokens=int(os.environ["LAST_USAGE"]),output_tokens=0,total_tokens=int(os.environ["LAST_USAGE"]))
            elif (counter and os.environ.get("EXTERNAL_DELTA")) or os.environ.get("EXTERNAL_BEFORE"):
                last=dict(input_tokens=10,output_tokens=0,total_tokens=10)
            steps=None
            if os.environ.get("LOCAL_STEPS_BY_COUNTER"):
                steps=json.loads(os.environ["LOCAL_STEPS_BY_COUNTER"]).get(str(counter))
            elif counter==1 and os.environ.get("FAILURE_LOCAL_STEPS"):
                steps=json.loads(os.environ["FAILURE_LOCAL_STEPS"])
            if steps:
                for step in steps:
                    info=dict(total_token_usage=step["total"])
                    if step.get("last") is not None:
                        info["last_token_usage"]=step["last"]
                    emit("event_msg",type="token_count",info=info)
            else:
                emit("event_msg",type="token_count",info=dict(last_token_usage=last,total_token_usage=endpoint))
            if os.environ.get("DUP_LAST"):
                emit("event_msg",type="token_count",info=dict(total_token_usage=json.loads(os.environ["DUP_LAST"])[counter]))
            if counter==1 and os.environ.get("DUP_FAILURE"):
                print(json.dumps(dict(type="event_msg",payload=dict(type="token_count",info=dict(last_token_usage=last,total_token_usage=endpoint)),timestamp=stamps[0])),file=out)
        if not (counter==1 and os.environ.get("OPEN_FAILURE") or open_second):
            emit("event_msg",type="task_complete",turn_id=turn)
        if value==140 and os.environ.get("AFTER_CLOSE"):
            emit("event_msg",type="token_count",turn_id="foreign",info=json.loads(os.environ["AFTER_CLOSE"]))
        if counter==0 and os.environ.get("AFTER_BOOTSTRAP_CLOSE"):
            info=dict(total_token_usage=dict(input_tokens=80,output_tokens=0,total_tokens=80))
            if os.environ.get("AFTER_BOOTSTRAP_LAST"):
                info["last_token_usage"]=dict(input_tokens=80,output_tokens=0,total_tokens=80)
            emit("event_msg",type="token_count",info=info)
        if counter==0 and os.environ.get("EMPTY_TASK"):
            emit("event_msg",type="task_started",turn_id="gap")
            emit("event_msg",type="task_complete",turn_id="gap")
        if counter and os.environ.get("BROKEN_RECORD"):
            print(os.environ["BROKEN_RECORD"], file=out)
        if counter and os.environ.get("TRUNCATED_TAIL"):
            out.write('{"type":')
            if os.environ.get("MALFORMED_LINE"):
                out.write(chr(10))
    path.chmod(0o600)
    if mode=="fail":
        print(json.dumps(dict(type="turn.failed",error=dict(message="content_filter"))),flush=True)
"""
    executable.write_text(
        script.replace(padding + marker, indent(code, padding) + padding + marker, 1)
    )
    monkeypatch.setenv("ROLLOUT_ROLE", role)
    monkeypatch.setenv("TOTALS", json.dumps(totals))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "impl.txt")


def _values(store, role, *, native=None):
    with store.begin_read() as conn:
        rows = conn.execute(
            """SELECT json_extract(r.payload,?),b.payload
        FROM scheduler_attempts a JOIN scheduler_codex_usage_active s USING(attempt_id)
        JOIN scheduler_codex_usage_revisions r USING(revision_id)
        JOIN scheduler_codex_usage_boundaries b ON b.boundary_id=r.boundary_id
        WHERE json_extract(b.payload,'$.role')=? ORDER BY a.rowid""",
            (
                "$.contribution.native." + native
                if native
                else "$.contribution.normalized.total_tokens",
                role,
            ),
        ).fetchall()
        assert all("DO-NOT-COPY-THIS" not in row[1] for row in rows)
        return [row[0] for row in rows]


def _cli(run):
    result = CliRunner().invoke(app, ["scheduler", "usage", run, "--output", "json"])
    assert result.exit_code == 0, result.stderr
    assert IMPLEMENTER_ID not in result.stdout
    return json.loads(result.stdout)


@pytest.mark.parametrize("unclosed", [False, True])
def test_f01_f02_failure_and_successor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, unclosed
):
    if unclosed:
        monkeypatch.setenv("OPEN_FAILURE", "1")
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100), None, usage(210)])
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    state = _run_until(tick, run, "blocked")
    assert state.block_reason_kind == "codex_implementer_failure"
    assert _values(tick.store, "implementer") == [100, 40]
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=_Clock())
        .retry(run, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    increment = 60 if unclosed else 70
    assert _values(tick.store, "implementer") == [100, 40, increment]
    if unclosed:
        assert _cli(successor)["direct"]["partial_attempts"] == 1
        _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"])
    # Reads are fully materialized, independent of mutable provider files.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "removed"))
    report = _cli(successor)
    assert report["direct"]["known_total_tokens"] == increment
    assert report["recovery_lineage"]["known_total_tokens"] == 140 + increment
    assert fake_clis["codex_implementer_counter"].read_text() == "3"


def test_f01_reviewer_quota(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path):
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "REVIEW", [33])
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "usage_limit")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "waiting_codex_capacity")
    assert _values(tick.store, "reviewer") == [33]
    assert _cli(run)["direct"]["known_total_tokens"] == 33


class TimeoutProvider(_InlineCodexBackend):
    def __init__(self, path):
        super().__init__(["timeout", "timeout", "timeout"])
        self.path = path

    def _execute_cursor_attempt(self, request):
        # The provider emits the rollout while the real runner owns the call.
        from unittest.mock import patch

        original = Path.write_text

        def emit(path, text, *args, **kwargs):
            if str(path).endswith(".jsonl"):
                write(
                    self.path,
                    task(
                        str(self.implementer_calls),
                        100 + self.implementer_calls * 20,
                        at=datetime.now(UTC),
                    ),
                )
            return original(path, text, *args, **kwargs)

        with patch.object(Path, "write_text", emit):
            return super()._execute_cursor_attempt(request)


@pytest.mark.parametrize(
    "stop",
    [
        "timeout",
        "abort",
        "lost",
        "late",
        "frozen",
        "stale",
        "rollback",
        "empty_rollback",
        "abort_rollback",
        "pending_abort",
        "tick_abort_rollback",
        "fence_rollback",
        "fence_insert",
        "preinsert",
        "preinsert_empty",
        "fence_preinsert",
        *(
            f"{failure}_{caller}{suffix}"
            for failure in ("preinsert", "postinsert")
            for caller in ("abort", "tick_abort")
            for suffix in ("", "_empty")
        ),
    ],
)
def test_f04_stopped_worker_restart(git_repo, scheduler_paths, monkeypatch, tmp_path, stop):
    path = local(tmp_path, monkeypatch, IMPLEMENTER_ID)
    backend = TimeoutProvider(path)
    clock = _Clock()
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, backend=backend, now_factory=clock)
    _drive_to_timeout(tick, scheduler_paths, run)
    assert _values(tick.store, "implementer") == [120]
    clock.advance(minutes=30)
    for _ in range(30):
        tick.run_once()
        if len(backend.launch_calls) == 2:
            break
    assert len(backend.launch_calls) == 2
    missing = stop in ("late", "empty_rollback") or stop.endswith("_empty")
    stop = stop.removesuffix("_empty")
    preinsert = stop.startswith("preinsert") or stop == "fence_preinsert"
    postinsert = stop in ("late", "frozen", "fence_insert") or stop.startswith("postinsert")
    direct_abort = stop in ("abort", "preinsert_abort", "postinsert_abort")
    tick_abort = stop in ("tick_abort_rollback", "preinsert_tick_abort", "postinsert_tick_abort")
    if stop == "timeout":
        _drive_to_timeout(tick, scheduler_paths, run, 2)
        expected = "failed"
    else:
        if not missing:
            write(path, task("lost", 140, at=datetime.now(UTC)))
        attempt = backend.launch_calls[-1]
        assert not attempt.result_envelope_path.exists()
        if preinsert:
            import sqlite3

            insert = tick.store.insert_usage_attempt_fact
            failed = False

            def fail_once(conn, values):
                nonlocal failed
                if not failed and values["logical_attempt_id"] == attempt.attempt_id:
                    failed = True
                    raise sqlite3.OperationalError("before first receipt insert")
                return insert(conn, values)

            monkeypatch.setattr(tick.store, "insert_usage_attempt_fact", fail_once)
        if tick_abort or stop in ("abort_rollback", "pending_abort"):
            from ai_dev_loop.scheduler.application.fake_attempt_backend import FakeAttemptScenario
            from ai_dev_loop.scheduler.application.usage_ingestion import UsageIngestionBarrier

            abort = SchedulerAbortService(
                tick.store, backend, artifacts=tick.artifacts, now_factory=clock
            )
            if tick_abort or stop == "pending_abort":
                backend.scenarios[attempt.attempt_id] = FakeAttemptScenario(stale_identity=True)
                abort.abort_run(run)
                _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"])
                # A statistical call without a stopped-worker observation cannot
                # acquire authority from the cancellation fence alone.
                with tick.store.begin_immediate() as conn:
                    settle_ingested_attempt_usage(
                        tick.store,
                        tick.artifacts,
                        conn,
                        attempt_id=attempt.attempt_id,
                        now=datetime.now(UTC),
                    )
                with tick.store.begin_read() as conn:
                    assert tick.store.get_reservation_for_run(conn, run)
                    assert tick.store.get_usage_attempt_fact(conn, attempt.attempt_id) is None
                del backend.scenarios[attempt.attempt_id]
                if stop == "pending_abort":
                    abort.abort_run(run)
            else:
                tick.store.usage_ingestion_barrier = "before_commit"
                with pytest.raises(UsageIngestionBarrier):
                    abort.abort_run(run)
            expected = "cancelled"
        elif direct_abort:
            if postinsert:
                tick.store.usage_write_fault = "insert_fact"
            SchedulerAbortService(
                tick.store, backend, artifacts=tick.artifacts, now_factory=clock
            ).abort_run(run)
            expected = "cancelled"
        else:
            # A restarted backend proves the exact worker absent. No result or fence.
            backend._launched.pop(attempt.attempt_id)
            expected = "uncertain"
    if stop.endswith("rollback"):
        from ai_dev_loop.scheduler.application.usage_ingestion import UsageIngestionBarrier

        if stop != "abort_rollback":
            tick.store.usage_ingestion_barrier = "before_commit"
            with pytest.raises(UsageIngestionBarrier):
                tick.run_once()
        receipt_path = next(scheduler_paths["artifact_root"].rglob("usage/stopped/*.json"))
        receipt_bytes = receipt_path.read_bytes()
        with tick.store.begin_read() as conn:
            pending = tick.store.get_usage_attempt_fact(conn, attempt.attempt_id)
            assert pending["settlement_status"] == "pending"
            assert (
                tick.artifacts.read_verified_bytes(
                    run,
                    json.loads(pending["source_paths"])[0],
                    expected_sha256=json.loads(pending["source_digests"])[0],
                )
                == receipt_bytes
            )
        write(
            path, task("later", 180, at=datetime.fromisoformat(json.loads(receipt_bytes)["stop"]))
        )
    if preinsert or postinsert:
        if not direct_abort:
            if postinsert:
                tick.store.usage_write_fault = "insert_fact"
            tick.run_once()
        if preinsert:
            assert failed
        with tick.store.begin_read() as conn:
            fact = tick.store.get_usage_attempt_fact(conn, attempt.attempt_id)
            assert fact["settlement_status"] == "pending"
            receipt = json.loads(
                tick.artifacts.read_verified_bytes(
                    run,
                    json.loads(fact["source_paths"])[0],
                    expected_sha256=json.loads(fact["source_digests"])[0],
                )
            )
            assert bool(receipt["usage_rollout"]) == (not missing)
            assert (
                receipt["launch_digest"]
                == tick.store.get_attempt_by_id(conn, attempt.attempt_id)["launch_intent_sha256"]
            )
        # Even a newly appended task with a backdated timestamp is outside the frozen prefix.
        write(path, task("later", 180, at=datetime.fromisoformat(receipt["stop"])))
    if stop.startswith("fence_"):
        SchedulerAbortService(
            tick.store, backend, artifacts=tick.artifacts, now_factory=clock
        ).abort_run(run)
        expected = "cancelled"
    if stop == "stale":
        from ai_dev_loop.scheduler.application.fake_attempt_backend import FakeAttemptScenario

        backend.scenarios[attempt.attempt_id] = FakeAttemptScenario(stale_identity=True)
        tick.run_once()
        with tick.store.begin_read() as conn:
            assert tick.store.get_attempt_by_id(conn, attempt.attempt_id)["status"] == "uncertain"
            assert tick.store.get_usage_attempt_fact(conn, attempt.attempt_id) is None
            assert tick.store.get_reservation_for_run(conn, run)
        _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"])
        with tick.store.begin_read() as conn:
            assert tick.store.get_usage_attempt_fact(conn, attempt.attempt_id) is None
        del backend.scenarios[attempt.attempt_id]
    restarted = _tick(
        git_repo, scheduler_paths, backend=backend, now_factory=clock, owner="restart"
    )
    for _ in range(4):
        restarted.run_once()
    with restarted.store.begin_read() as conn:
        assert (
            conn.execute(
                "SELECT status FROM scheduler_attempts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
            == expected
        )
        assert len(backend.launch_calls) == 2
        if stop == "stale":
            assert restarted.store.get_reservation_for_run(conn, run)
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM scheduler_events WHERE event_kind='attempt_uncertain' AND run_id=?",
                    (run,),
                ).fetchone()[0]
                == 1
            )
    if stop.endswith("rollback"):
        assert receipt_path.read_bytes() == receipt_bytes
    if missing:
        assert _values(restarted.store, "implementer") == [120, None]
        assert _cli(run)["direct"]["known_total_tokens"] == 120
        return
    assert _values(restarted.store, "implementer") == [120, 20]
    assert _cli(run)["direct"]["known_total_tokens"] == 140
    if stop.startswith("fence_"):
        import sqlite3

        with restarted.store.begin_read() as conn:
            settled = restarted.store.get_usage_attempt_fact(conn, attempt.attempt_id)
            assert settled["completion_fence_id"] is None
            assert (
                settled["terminal_status"]
                == json.loads(settled["fact_payload"])["terminal_status"]
                == "uncertain"
            )
            assert json.loads(settled["provenance_json"])["completion_fence_id"] is None
            assert restarted.store.get_attempt_by_id(conn, attempt.attempt_id)[
                "completion_fence_id"
            ]
        copy = tmp_path / "restored.db"
        with sqlite3.connect(scheduler_paths["db_path"]) as src, sqlite3.connect(copy) as dst:
            src.backup(dst)
        assert (
            scheduler_usage(
                run, db_path=copy, artifact_root=tmp_path / "missing"
            ).direct.known_total_tokens
            == 140
        )
    if stop in ("abort", "lost", "pending_abort", "abort_rollback") or stop.startswith(
        ("fence_", "preinsert", "postinsert")
    ):
        path.unlink()
        with restarted.store.begin_read() as conn:
            original = conn.execute("SELECT * FROM scheduler_codex_usage_boundaries").fetchall()
        _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"])
        with restarted.store.begin_read() as conn:
            assert (
                original
                == conn.execute("SELECT * FROM scheduler_codex_usage_boundaries").fetchall()
            )
        assert _cli(run)["direct"]["known_total_tokens"] == 140
    if stop == "lost":
        # A subsequent abort must retain the already settled, fenced-off interval.
        SchedulerAbortService(
            restarted.store, backend, artifacts=restarted.artifacts, now_factory=clock
        ).abort_run(run)
        assert _cli(run)["direct"]["known_total_tokens"] == 140
        assert len(backend.launch_calls) == 2


def _backfill(db, root, *, conflicts=0):
    from ai_dev_loop.scheduler.application.usage_backfill import (
        UsageBackfillRequest,
        run_usage_backfill,
    )

    resume = None
    reports = []
    for mode, limit in (("check", 50), ("apply", 1), ("apply", 1), ("apply", 50)):
        report = run_usage_backfill(
            UsageBackfillRequest(
                mode, "all", None, max_attempts=limit, resume_job_id=resume if limit == 1 else None
            ),
            db_path=db,
            artifact_root=root,
        )
        assert report.conflicting == conflicts
        reports.append(report)
        resume = report.job_id if limit == 1 and report.job_status != "completed" else None
    return reports


def _sdk(n):
    return {**usage(n), "cache_read_tokens": 0, "cache_write_tokens": 0}


@pytest.mark.parametrize("late", [False, True, "equal", "equal_optional", "lost_reconciliation"])
def test_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late):
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON",
        json.dumps(
            [_sdk(20 if late in ("equal", "equal_optional") else 12)]
            if late
            else [_sdk(12), _sdk(8)]
        ),
    )
    final = _sdk(20)
    if late == "equal_optional":
        final["reasoning_tokens"] = 0
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(final))
    if late:
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        if late == "lost_reconciliation":
            monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Usage SDK"
    )
    if late:
        for _ in range(60):
            if any(
                i.action == "cursor_sdk_reconciliation_requested"
                for i in tick.run_once().run_receipts
            ):
                break
        prefix = 20 if late in ("equal", "equal_optional") else 12
        assert _cli(run)["direct"]["known_total_tokens"] == prefix
        store.usage_write_fault = "update_fact"
    _tick_until_kind(tick, store, run, "completed", limit=160)
    if late:
        with store.begin_read() as conn:
            row = conn.execute(
                "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
            ).fetchone()
            assert row["settlement_status"] == "pending"
            assert (
                json.loads(
                    conn.execute(
                        "SELECT normalized_payload FROM scheduler_usage_observations WHERE provider='cursor'"
                    ).fetchone()[0]
                )["total_tokens"]
                == prefix
            )
        restarted = _restart_tick(git_repo, db, root)
        restarted.run_once()
        for _ in range(2):
            with restarted.store.begin_immediate() as conn:
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row["publisher_attempt_id"],
                    now=datetime.now(UTC),
                )
        restarted.run_once()
        with restarted.store.begin_read() as conn:
            snapshots = conn.execute(
                """SELECT json_extract(normalized_payload,'$.total_tokens')
                FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"""
            ).fetchall()
            assert [item[0] for item in snapshots] == [prefix, 20]
            fact = conn.execute(
                "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
            ).fetchone()
            original, active = conn.execute(
                "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"
            ).fetchall()
            assert original["availability"] == "partial" and active["availability"] == "known"
            assert original["publisher_attempt_id"] == original["logical_attempt_id"]
            assert (
                active["publisher_attempt_id"]
                == fact["publisher_attempt_id"]
                != original["publisher_attempt_id"]
            )
            assert (
                active["import_origin"]
                == fact["import_origin"]
                == json.loads(fact["fact_payload"])["import_origin"]
                == "reconciliation"
            )
            assert json.loads(fact["source_digests"]) == [active["source_digest"]]
            assert json.loads(fact["fact_payload"])["observation_ids"] == [active["observation_id"]]
            assert (
                conn.execute(
                    """SELECT json_array_length(fact_payload,'$.observation_ids')
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
                ).fetchone()[0]
                == 1
            )
    report = scheduler_usage(run, db_path=db, artifact_root=root)
    cursor = next(row for row in report.direct.breakdowns if row.provider == "cursor")
    assert (cursor.known_total_tokens, cursor.known_attempts) == (20, 1)
    assert sends.read_text() == "1"
    assert _cli(run)["direct"]["known_total_tokens"] == 20
    if late:
        _backfill(db, root)
        import sqlite3

        copy = tmp_path / "restored.db"
        with sqlite3.connect(db) as source, sqlite3.connect(copy) as target:
            source.backup(target)
        assert (
            scheduler_usage(
                run, db_path=copy, artifact_root=tmp_path / "absent"
            ).direct.known_total_tokens
            == 20
        )
    if late is True:
        _check_reconciliation_bindings(store, root, run)


def _check_reconciliation_bindings(store, root, run):
    from ai_dev_loop.integration_api.process_output_auth import authenticate_process_attempt
    from ai_dev_loop.scheduler.application.cursor_usage import verify_sdk_usage
    from ai_dev_loop.scheduler.domain.token_usage import UsageObservationV1
    from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
        ReadOnlyProtectedArtifactStore,
    )

    artifacts = ReadOnlyProtectedArtifactStore(root)
    with store.begin_read() as conn:
        attempt = conn.execute(
            """SELECT a.*, e.effect_kind FROM scheduler_attempts a
            JOIN scheduler_effects e USING(dispatch_id)
            WHERE e.effect_kind='cursor.reconcile_sdk_run'"""
        ).fetchone()
        authenticated = authenticate_process_attempt(
            artifacts.run_root(run), attempt, effect_kind=attempt["effect_kind"]
        )
    outcome = authenticated.outcome
    (binding,) = outcome["usage_observations"]
    observation = UsageObservationV1.model_validate_json(
        artifacts.read_verified_bytes(run, binding["path"], expected_sha256=binding["sha256"])
    )
    metadata = artifacts.read_verified_bytes(
        run, observation.source_artifact_path, expected_sha256=observation.source_artifact_sha256
    )
    for key in ("agent_id", "source_journal_sha256", "attempt_id", "source_attempt_id"):
        with pytest.raises(ValueError):
            verify_sdk_usage(
                artifacts,
                observation,
                {**authenticated.invocation, key: "0" * 64},
                outcome,
                metadata,
                binding["sha256"],
            )
    with pytest.raises(ValueError):
        verify_sdk_usage(
            artifacts, observation, authenticated.invocation, outcome, metadata, "0" * 64
        )


@pytest.mark.parametrize(
    ("case", "kind", "coverage", "sends"),
    [
        ("preflight", "blocked", "not_applicable", 0),
        ("cancelled", "blocked", "unknown", 1),
        ("resource_exhausted", "waiting_usage_limit", "unknown", 1),
    ],
)
def test_f03_no_counter(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case, kind, coverage, sends
):
    counter = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(counter))
    if case == "preflight":
        monkeypatch.setenv("FAKE_CURSOR_SDK_TURN_PREFLIGHT_FAILURE", "1")
    elif case == "cancelled":
        monkeypatch.setenv("FAKE_CURSOR_SDK_TERMINAL_STATUS", "cancelled")
    else:
        monkeypatch.setenv("FAKE_CURSOR_SDK_RATE_LIMIT", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_TERMINAL_STATUS", "failed")
    run, _, _, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="No usage"
    )
    if case == "resource_exhausted":
        sdk = tmp_path / "fake-sdk-no-usage/cursor_sdk.py"
        sdk.write_text(
            sdk.read_text().replace(
                'self.code = "rate_limited"', 'self.code = "resource_exhausted"'
            )
        )
    _tick_until_kind(tick, store, run, kind)
    report = _cli(run)["direct"]
    assert report["coverage"] == coverage and report["known_total_tokens"] is None
    assert (int(counter.read_text()) if counter.exists() else 0) == sends
    with store.begin_read() as conn:
        assert (
            conn.execute(
                "SELECT coverage FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
            ).fetchone()[0]
            == coverage
        )
        assert conn.execute("SELECT COUNT(*) FROM scheduler_usage_observations").fetchone()[0] == 0


@pytest.mark.parametrize(
    "terminal",
    [
        False,
        True,
        8,
        20,
        "duplicate",
        "enriched",
        "bad",
        "bad_reverse",
        "bad_invalid",
        "bad_invalid_reverse",
    ],
)
def test_f04_killed_sdk_stream(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal):
    from tests.integration.test_phase25_2_sdk_workflow import (
        OwnedProcessGroupBackend,
        _wait_for_path,
    )

    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    duplicate = terminal in ("duplicate", "enriched")
    enriched = terminal == "enriched"
    bad = terminal if isinstance(terminal, str) and terminal.startswith("bad") else ""
    if duplicate or bad:
        terminal = False
    get_usage = terminal if terminal in (8, 20) else None
    if get_usage:
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(get_usage)))
        terminal = False
    backend = OwnedProcessGroupBackend()
    counter = tmp_path / "sends"
    marker = tmp_path / "deadline"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(counter))
    if terminal:
        monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(12)))
    else:
        monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_JSON", json.dumps(_sdk(12)))
        monkeypatch.setenv("FAKE_CURSOR_SDK_WAIT_FOR_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_DEADLINE_MARKER", str(marker))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TERMINAL_STATUS", "failed")
    run, db, _, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Killed usage", backend=backend
    )
    if bad:
        _duplicate_second(tmp_path / "fake-sdk-killed-usage/cursor_sdk.py")
        readings = [_sdk(8), {"total_tokens": 8} if "invalid" in bad else _sdk(7)]
        if bad.endswith("_reverse"):
            readings.reverse()
        monkeypatch.setenv(
            "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps([_sdk(12), *readings])
        )
    if duplicate:
        _same_offset(tmp_path / "fake-sdk-killed-usage/cursor_sdk.py")
        first = dict(_sdk(12), input_tokens=9, output_tokens=3)
        events = [first, dict(first, reasoning_tokens=2)]
        monkeypatch.setenv(
            "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON",
            json.dumps(events if enriched else events[::-1]),
        )
    if terminal:
        sdk = tmp_path / "fake-sdk-killed-usage/cursor_sdk.py"
        sdk.write_text(
            sdk.read_text().replace(
                'usage_json = os.environ.get("FAKE_CURSOR_SDK_USAGE_JSON", "").strip()',
                'usage_json = os.environ.get("FAKE_CURSOR_SDK_USAGE_JSON", "").strip(); Path(os.environ["FAKE_CURSOR_SDK_DEADLINE_MARKER"] + ".armed").touch() if usage_json else None',
            )
        )
    for _ in range(40):
        tick.run_once()
        if len(backend.processes) == 2:
            break
        for worker in backend.processes.values():
            worker.wait(timeout=10)
    assert len(backend.processes) == 2
    source = list(backend.processes)[-1]
    worker = backend.processes[source]
    try:
        _wait_for_path(marker.with_suffix(".closing" if terminal else ".armed"))
        assert not backend.requests[source].result_envelope_path.exists()
    finally:
        worker.kill()
        worker.wait(timeout=5)
    assert counter.read_text() == "1"
    monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON", raising=False)
    restarted = _restart_tick(git_repo, db, store.usage_artifacts.artifact_root, backend=backend)
    for _ in range(45):
        restarted.run_once()
        for worker in backend.processes.values():
            worker.wait(timeout=10)
        with restarted.store.begin_read() as conn:
            state = restarted.store.load_validated_snapshot(conn, run)[0]
        if state.kind == "blocked":
            break
    assert state.kind == "blocked" and state.block_reason_kind == "cursor_failure"
    for _ in range(2):
        restarted.run_once()
    assert len(backend.processes) == 3 and counter.read_text() == "1"
    if get_usage:
        _assert_interrupted_sdk(
            git_repo, run, db, store.usage_artifacts.artifact_root, get_usage, counter, tmp_path
        )
        return
    report = _cli(run)["direct"]
    assert report["known_total_tokens"] == 12 and report["partial_attempts"] == 1
    with store.begin_read() as conn:
        before = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()
        observation = conn.execute("SELECT * FROM scheduler_usage_observations").fetchone()
    if duplicate:
        assert json.loads(observation["native_payload"])["reasoning_tokens"] == 2
        copy = _reconstruct_sdk(db, store.usage_artifacts.artifact_root, tmp_path, False)
        assert (
            scheduler_usage(
                run, db_path=copy, artifact_root=tmp_path / "absent"
            ).direct.known_total_tokens
            == 12
        )
    if bad:
        assert "conflicting_cursor_usage_evidence" in report["diagnostics"]
        assert ("invalid_cursor_usage_evidence" in report["diagnostics"]) == ("invalid" in bad)
        copy = _reconstruct_sdk(db, store.usage_artifacts.artifact_root, tmp_path, True)
        rebuilt = scheduler_usage(run, db_path=copy, artifact_root=tmp_path / "absent").direct
        assert rebuilt.known_total_tokens == 12 and rebuilt.partial_attempts == 1
        assert "conflicting_cursor_usage_evidence" in rebuilt.diagnostics
    for ready in _backfill(db, store.usage_artifacts.artifact_root, conflicts=int(bool(bad))):
        assert ready.partial == 1 and ready.known == ready.unknown == 0
    with store.begin_read() as conn:
        after = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()
        for field in (
            "source_paths",
            "source_digests",
            "publisher_attempt_id",
            "import_origin",
            "binding_sha256",
            "payload_sha256",
        ):
            assert before[field] == after[field]
        assert observation == conn.execute("SELECT * FROM scheduler_usage_observations").fetchone()
    assert _cli(run)["direct"] == report
    with SqliteSchedulerStore.open_readonly(db).begin_read() as conn:
        assert conn.execute(
            "SELECT logical_attempt_id,json_extract(normalized_payload,'$.total_tokens') FROM scheduler_usage_observations"
        ).fetchone()[:] == (source, 12)


def test_f02_disagreement_retains_stdout_without_publishing_total(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
):
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [140])
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed")
    assert _values(tick.store, "implementer") == [None]
    with tick.store.begin_read() as conn:
        assert (
            conn.execute(
                "SELECT json_extract(normalized_payload,'$.total_tokens') FROM scheduler_usage_observations WHERE role='implementer'"
            ).fetchone()[0]
            == 100
        )
    report = _cli(run)["direct"]
    assert report["known_total_tokens"] is None and report["coverage"] == "unknown"
    for ready in _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"]):
        assert ready.known == 0 and ready.unknown == 2
        assert "codex_rollout_conflict" in ready.diagnostics


@pytest.mark.parametrize("deadline", [False, True])
def test_r07_replay_interrupted_after_usage(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, deadline
):
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps([_sdk(12)]))
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Interrupted replay"
    )
    sdk = tmp_path / "fake-sdk-interrupted-replay/cursor_sdk.py"
    code = sdk.read_text()
    start = code.index("def observe(self, after_offset=None):")
    marker = "yield SimpleNamespace(offset=str(len(usages) + 2)"
    index = code.index(marker, start)
    failure = (
        "signal.raise_signal(signal.SIGALRM)"
        if deadline
        else "raise RuntimeError('interrupted replay')"
    )
    # get_run() reads usage directly from the handle, independently of wait().
    code = code[:index] + failure + "\n" + code[code.index("    def wait(self):", index) :]
    sdk.write_text(
        code.replace(
            "self._status = status",
            """self._status = status
        raw = os.environ.get("FAKE_CURSOR_SDK_USAGE_JSON")
        self.usage = SimpleNamespace(**json.loads(raw)) if raw else None""",
        )
    )
    state = _tick_until_kind(tick, store, run, "blocked")
    assert state.block_reason_kind == (
        "cursor_sdk_reconciliation_failed" if deadline else "cursor_sdk_native_unavailable"
    )
    assert sends.read_text() == "1"
    direct = _cli(run)["direct"]
    assert direct["known_total_tokens"] == 12 and direct["partial_attempts"] == 1
    _backfill(db, root)
    assert _cli(run)["direct"] == direct
    assert sends.read_text() == "1"
    # The existing abort flow requests a second, read-only observation.
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(20)))
    assert tick._run_abort.abort_run(run).abort_persisted
    for _ in range(20):
        tick.run_once()
        with store.begin_read() as conn:
            if store.get_reservation_for_run(conn, run) is None:
                break
    for _ in range(2):
        tick.run_once()
    assert _cli(run)["direct"]["known_total_tokens"] == 20
    _backfill(db, root)
    assert _cli(run)["direct"]["known_total_tokens"] == 20
    assert sends.read_text() == "1"


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize(
    "gap",
    [
        "GLOBAL_GAP",
        "EMPTY_TASK",
        "FOREIGN_TASK",
        "FOREIGN_RESUME",
        "FOREIGN_MODEL",
        "QUOTA_REPEAT",
        *(
            name + "_" + suffix
            for name in ("FOREIGN_RESUME", "FOREIGN_MODEL")
            for suffix in ("REPEAT", "TRUNCATED", "BOTH")
        ),
    ],
)
def test_r01_stdout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, gap):
    variant = gap.rsplit("_", 1)[-1]
    if variant in ("REPEAT", "TRUNCATED", "BOTH") and gap.startswith("FOREIGN_"):
        gap = gap.rsplit("_", 1)[0]
        if variant != "TRUNCATED":
            monkeypatch.setenv("REPEAT_START", "1")
        if variant != "REPEAT":
            monkeypatch.setenv("TRUNCATED_TAIL", "1")
    totals = [140] if gap in ("GLOBAL_GAP", "FOREIGN_TASK") else [100, 140]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, totals)
    monkeypatch.setenv("FOREIGN_TASK" if gap == "FOREIGN_RESUME" else gap, "1")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(n) if gap != "QUOTA_REPEAT" or n == 100 else None for n in totals]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE", "no_findings" if len(totals) == 1 else "findings,no_findings"
    )
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed", limit=160)
    for _ in range(2):
        assert _values(
            tick.store, "implementer" if role == "IMPLEMENTER" else "reviewer"
        ) == totals[:-1] + [40 if gap == "QUOTA_REPEAT" else None]
        _backfill(scheduler_paths["db_path"], scheduler_paths["artifact_root"])
    if gap in ("FOREIGN_RESUME", "FOREIGN_MODEL"):
        _replay_codex(tick)
        _reconstruct_codex(
            scheduler_paths["db_path"],
            run,
            "implementer" if role == "IMPLEMENTER" else "reviewer",
            [100, None],
            scheduler_paths,
            tmp_path,
            monkeypatch,
        )


@pytest.mark.parametrize(
    "mode",
    [
        "finished",
        "deadline",
        "error",
        "contradiction",
        "disjoint",
        "overlap",
        "multi",
        "zero_event",
        "optional",
        "duplicate",
        "conflict",
        "promotion",
    ],
)
def test_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode):
    import sqlite3

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps([_sdk(12)]))
    replay = [12]
    if mode in ("finished", "deadline", "error", "contradiction", "optional"):
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        if mode == "optional":
            monkeypatch.setenv(
                "FAKE_CURSOR_SDK_USAGE_JSON", json.dumps({**_sdk(20), "reasoning_tokens": 0})
            )
        if mode == "contradiction":
            monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(18)))
    elif mode in ("disjoint", "promotion"):
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
        replay = [8]
    elif mode == "zero_event":
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
        replay = [0]
    elif mode == "multi":
        monkeypatch.setenv(
            "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps([_sdk(7), _sdk(5)])
        )
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
        replay = [5, 8]
    elif mode == "overlap":
        replay = [12, 8]
    elif mode == "conflict":
        replay = [20]
    if mode in ("deadline", "error", "promotion"):
        monkeypatch.setenv("FAKE_REPLAY_END", "deadline" if mode == "deadline" else "error")
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps([_sdk(n) for n in replay])
    )
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="SDK publications"
    )
    blocked = mode in ("deadline", "error", "promotion")
    state = _tick_until_kind(tick, store, run, "blocked" if blocked else "completed", limit=160)
    if blocked:
        assert state.block_reason_kind == (
            "cursor_sdk_reconciliation_failed"
            if mode == "deadline"
            else "cursor_sdk_native_unavailable"
        )
    expected = 12 if mode in ("duplicate", "conflict", "contradiction", "zero_event") else 20

    def check():
        direct = _cli(run)["direct"]
        assert direct["known_total_tokens"] == expected
        if mode in ("conflict", "contradiction"):
            assert any("conflict" in code for code in direct["diagnostics"])
        else:
            assert not any("conflict" in code for code in direct["diagnostics"])
        assert sends.read_text() == "1"

    check()
    restarted = _restart_tick(git_repo, db, root)
    with store.begin_read() as conn:
        publishers = conn.execute(
            "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid"
        ).fetchall()
    assert len(publishers) >= 2
    for _ in range(2):
        with restarted.store.begin_immediate() as conn:
            for row in publishers:
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row[0],
                    now=datetime.now(UTC),
                )
    restarted.run_once()
    check()
    _backfill(db, root, conflicts=int(mode in ("conflict", "contradiction")))
    check()
    if mode in ("multi", "overlap", "disjoint", "promotion", "zero_event"):
        with restarted.store.begin_read() as conn:
            original, union = conn.execute(
                "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"
            ).fetchall()
            assert json.loads(original["native_payload"])["total_tokens"] == 12
            assert original["publisher_attempt_id"] != union["publisher_attempt_id"]
            assert union["availability"] == "partial"
            assert len(json.loads(union["source_event_offsets"])) == (3 if mode == "multi" else 2)
            assert json.loads(union["native_payload"])["total_tokens"] == expected
    if mode == "promotion":
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        assert tick._run_abort.abort_run(run).abort_persisted
        for _ in range(20):
            tick.run_once()
            with store.begin_read() as conn:
                if store.get_reservation_for_run(conn, run) is None:
                    break
        _backfill(db, root)
        check()
        assert _cli(run)["direct"]["known_attempts"] == 1
    copy = tmp_path / "restored.db"
    with sqlite3.connect(db) as source, sqlite3.connect(copy) as target:
        source.backup(target)
    assert (
        scheduler_usage(
            run, db_path=copy, artifact_root=tmp_path / "gone"
        ).direct.known_total_tokens
        == expected
    )
    if mode in ("multi", "disjoint", "conflict", "contradiction"):
        # Reconstruct a separate historical fixture without touching the live ledger.
        with sqlite3.connect(copy) as target:
            target.execute("DELETE FROM scheduler_usage_observations WHERE provider='cursor'")
            target.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider='cursor'")
        from ai_dev_loop.scheduler.application.usage_backfill import (
            UsageBackfillRequest,
            run_usage_backfill,
        )

        for _ in range(2):
            result = run_usage_backfill(
                UsageBackfillRequest("apply", "all", None), db_path=copy, artifact_root=root
            )
            assert result.conflicting == int(mode in ("conflict", "contradiction"))
            assert (
                scheduler_usage(
                    run, db_path=copy, artifact_root=tmp_path / "gone"
                ).direct.known_total_tokens
                == expected
            )


@pytest.mark.parametrize(
    "case",
    [
        "under",
        "changed",
        "compatible",
        "reasoning",
        "zero",
        "enrich",
        "mismatch",
        "under_deadline",
        "changed_deadline",
        "compatible_deadline",
        "required_mismatch",
        "reasoning_replay",
        "enrich_replay",
        "mismatch_replay",
        "malformed_total",
        "malformed_categories",
        "malformed_overlap",
        "later_abort_deadline",
    ],
)
def test_r09_r13_mixed_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case):
    import sqlite3

    from ai_dev_loop.scheduler.application.usage_backfill import (
        UsageBackfillRequest,
        run_usage_backfill,
    )

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    repeated = case.endswith("_replay")
    case = case.removesuffix("_replay")
    deadline = case.endswith("_deadline")
    case = case.removesuffix("_deadline")
    if deadline:
        monkeypatch.setenv("FAKE_REPLAY_END", "deadline")
    live = _sdk(12)
    replay = []
    malformed = case.startswith("malformed")
    if malformed or case in ("under", "compatible", "changed", "later_abort"):
        if case != "changed":
            monkeypatch.setenv("FAKE_REPLAY_START", "3")
        replay = [_sdk(20 if case == "changed" else 8)]
        terminal = _sdk(14 if case in ("under", "later_abort") else 20)
        if case == "malformed_overlap":
            monkeypatch.setenv("FAKE_REPLAY_START", "2")
            replay = [live, _sdk(8)]
        if malformed:
            terminal = (
                {"total_tokens": 20}
                if case == "malformed_total"
                else {**_sdk(10), "total_tokens": 20}
            )
    else:
        live.update(input_tokens=9, output_tokens=3)
        terminal = live.copy()
        if case != "enrich":
            live["reasoning_tokens"] = 0 if case == "zero" else 2
        if case in ("enrich", "mismatch"):
            terminal["reasoning_tokens"] = 1 if case == "mismatch" else 2
        if case == "required_mismatch":
            terminal.update(input_tokens=8, output_tokens=4)
        if repeated:
            replay = [terminal.copy()]
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps([live]))
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps(replay))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_GET_USAGE_JSON" if deadline else "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(terminal),
    )
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Mixed SDK evidence"
    )
    state = _tick_until_kind(tick, store, run, "blocked" if deadline else "completed", limit=160)
    if deadline:
        assert state.block_reason_kind == "cursor_sdk_reconciliation_failed"
    conflict = case in ("under", "changed", "mismatch", "required_mismatch", "later_abort")
    expected = 20 if case == "compatible" or malformed else 12

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.known_total_tokens == expected
        assert cursor.coverage == ("partial" if conflict or deadline or malformed else "complete")
        if malformed:
            assert "invalid_cursor_usage_evidence" in report.diagnostics
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        if case in ("reasoning", "zero", "enrich"):
            assert cursor.native_categories["reasoning_tokens"].known_total == (
                0 if case == "zero" else 2
            )
        assert sends.read_text() == "1"

    check(db)
    if case == "later_abort":
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        assert tick._run_abort.abort_run(run).abort_persisted
        for _ in range(40):
            tick.run_once()
            with store.begin_read() as conn:
                if store.get_reservation_for_run(conn, run) is None:
                    break
        else:
            pytest.fail("abort did not settle")
        check(db)
    with store.begin_read() as conn:
        original = conn.execute(
            "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid LIMIT 1"
        ).fetchone()
        assert original["availability"] == "partial"
        assert json.loads(original["native_payload"])["reasoning_tokens"] == live.get(
            "reasoning_tokens"
        )
        publishers = conn.execute(
            "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid"
        ).fetchall()
    for _ in range(2):
        with store.begin_immediate() as conn:
            for row in publishers:
                settle_ingested_attempt_usage(
                    store, tick.artifacts, conn, attempt_id=row[0], now=datetime.now(UTC)
                )
        check(db)
    _backfill(db, root, conflicts=int(conflict))
    check(db)
    with store.begin_read() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"
        ).fetchall()
        assert rows[0] == original and len(rows) == (1 if conflict else 2)
        fact = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()
        assert fact["publisher_attempt_id"] == rows[-1]["publisher_attempt_id"]
        if not conflict:
            assert (
                fact["publisher_attempt_id"]
                == publishers[-1][0]
                != original["publisher_attempt_id"]
            )
            assert rows[-1]["source_digest"] in json.loads(fact["source_digests"])
    copy = tmp_path / "copy.db"
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
    check(copy)
    with sqlite3.connect(copy) as dst:
        dst.execute("DELETE FROM scheduler_usage_observations WHERE provider='cursor'")
        dst.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider='cursor'")
    for _ in range(2):
        ready = run_usage_backfill(
            UsageBackfillRequest("apply", "all", None), db_path=copy, artifact_root=root
        )
        assert ready.conflicting == int(conflict)
        check(copy)


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize(
    "case",
    [
        "intervening",
        "unchanged",
        "global_only",
        "global_after_task",
        "uncontested",
        "dup_first",
        "dup_last",
        "dup_zero",
        "dup_conflict",
        "fallback",
        "quota_optional",
        "quota_omit",
        "quota_conflict",
        "categories",
        "zero",
        "missing",
        "conflict",
    ],
)
def test_r01_r14_r19_endpoints(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case
):
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, [100, 140])
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    stdout = [usage(100), usage(140)]
    if case in ("unchanged", "global_only", "global_after_task", "uncontested"):
        monkeypatch.setenv("NO_MARKERS", "1")
        if case in ("global_only", "global_after_task"):
            monkeypatch.setenv("GLOBAL_ONLY", "1")
    elif case in ("intervening", "fallback"):
        monkeypatch.setenv("NO_TARGET", "1")
    elif case.startswith("quota_"):
        previous = usage(100)
        snapshot = dict(previous, cached_input_tokens=25)
        if case != "quota_optional":
            previous["cached_input_tokens"] = 25
            snapshot = (
                usage(100) if case == "quota_omit" else dict(previous, cached_input_tokens=26)
            )
        monkeypatch.setenv("LOCAL_COUNTERS", json.dumps([previous, usage(140)]))
        monkeypatch.setenv("QUOTA_OPTIONAL", json.dumps([snapshot, snapshot]))
        if case != "quota_conflict":
            stdout[1] = None
    else:
        endpoints = [
            dict(input_tokens=n - out, output_tokens=out, total_tokens=n)
            for n, out in [(100, 10), (140, 20)]
        ]
        stdout = [
            dict(item, cached_input_tokens=c, reasoning_output_tokens=r)
            for item, c, r in zip(endpoints, [25, 35], [2, 6], strict=True)
        ]
        if case in ("zero", "dup_zero"):
            for item in stdout:
                item.update(cached_input_tokens=0, reasoning_output_tokens=0)
        if case == "missing":
            del stdout[0]["cached_input_tokens"]
            del stdout[1]["reasoning_output_tokens"]
        if case == "conflict":
            endpoints[1]["cached_input_tokens"] = 36
        if case.startswith("dup_"):
            monkeypatch.setenv(
                "DUP_FIRST" if case == "dup_first" else "DUP_LAST", json.dumps(endpoints)
            )
            endpoints, stdout = stdout, endpoints
            if case == "dup_conflict":
                stdout[1]["cached_input_tokens"] = 36
        monkeypatch.setenv("LOCAL_COUNTERS", json.dumps(endpoints))
    monkeypatch.setenv("FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    if case in ("intervening", "unchanged", "global_after_task"):
        for _ in range(100):
            tick.run_once()
            if _values(tick.store, key) == [100]:
                break
        assert _values(tick.store, key) == [100]
        path = next((tmp_path / "private/sessions").glob("rollout-synthetic*"))
        write(path, task("other", 130, at=datetime.now(UTC)))
    _run_until(tick, run, "completed", limit=160)
    with tick.store.begin_read() as conn:
        original = conn.execute(
            "SELECT * FROM scheduler_usage_observations ORDER BY rowid"
        ).fetchall()
    for _ in range(2):
        assert _values(tick.store, key) == [
            100,
            None
            if case
            in (
                "intervening",
                "conflict",
                "quota_conflict",
                "unchanged",
                "global_only",
                "global_after_task",
                "dup_conflict",
            )
            else 40,
        ]
        direct = _cli(run)["direct"]
        rows = [r for r in direct["breakdowns"] if r["provider"] == "codex" and r["role"] == key]
        if case in ("intervening", "quota_conflict", "unchanged", "global_after_task"):
            assert "codex_rollout_attribution_gap" in direct["diagnostics"]
        if case == "global_only":
            assert "codex_rollout_global_gap" in direct["diagnostics"]
        if case == "dup_conflict":
            assert "codex_rollout_conflict" in direct["diagnostics"]
        if case in ("categories", "missing", "zero", "dup_first", "dup_last", "dup_zero"):
            for name, expected in [
                ("cached_input_tokens", [25, 10]),
                ("reasoning_output_tokens", [2, 4]),
            ]:
                if case == "missing":
                    expected = [None, None] if name == "cached_input_tokens" else [2, None]
                if case in ("zero", "dup_zero"):
                    expected = [0, 0]
                assert _values(tick.store, key, native=name) == expected
                if role == "REVIEW":
                    expected = [
                        sum(v for v in expected if v is not None)
                        if any(v is not None for v in expected)
                        else None
                    ]
                assert [
                    row["native_categories"][name]["known_total"]
                    for row in sorted(rows, key=lambda row: row["stage"] != "initial")
                ] == expected
        with tick.store.begin_immediate() as conn:
            for row in original:
                settle_ingested_attempt_usage(
                    tick.store,
                    tick.artifacts,
                    conn,
                    attempt_id=row["publisher_attempt_id"],
                    now=datetime.now(UTC),
                )
        _backfill(db, scheduler_paths["artifact_root"])
        with tick.store.begin_read() as conn:
            assert (
                conn.execute("SELECT * FROM scheduler_usage_observations ORDER BY rowid").fetchall()
                == original
            )


@pytest.mark.parametrize("terminal", [None, 8, 20])
def test_r13_active_abort(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal):
    from tests.integration import test_phase25_3_sdk_recovery as sdk

    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_JSON", json.dumps(_sdk(12)))
    if terminal:
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(terminal)))
    sdk.test_abort_active_sdk_send_persists_native_obligation_until_idempotent_release(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
    )
    db = isolated_xdg / "state/ai_dev_loop/engine.sqlite3"
    with SqliteSchedulerStore(db).begin_read() as conn:
        run = conn.execute("SELECT run_id FROM scheduler_runs").fetchone()[0]
    _assert_interrupted_sdk(
        git_repo,
        run,
        db,
        db.parent / "artifacts",
        terminal,
        tmp_path / "active-abort-send-count",
        tmp_path,
    )


@pytest.mark.parametrize("terminal", [None, 20])
@pytest.mark.parametrize("case", ["contradiction", "malformed", "independent"])
def test_r13_active_abort_checkpoint(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal, case
):
    from tests.integration import test_phase25_3_sdk_recovery as sdk

    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    submit = sdk._submit_sdk_run

    def setup(*args, **kwargs):
        result = submit(*args, **kwargs)
        path = tmp_path / "fake-sdk-sdk-active-abort-obligation/cursor_sdk.py"
        (_duplicate_second if case == "independent" else _same_offset)(path)
        return result

    monkeypatch.setattr(sdk, "_submit_sdk_run", setup)
    events = [_sdk(8), _sdk(7)]
    if case == "malformed":
        events = [{"total_tokens": 8}]
    if case == "independent":
        events.insert(0, _sdk(12))
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps(events))
    if terminal:
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(terminal)))
    sdk.test_abort_active_sdk_send_persists_native_obligation_until_idempotent_release(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
    )
    db = isolated_xdg / "state/ai_dev_loop/engine.sqlite3"
    root = db.parent / "artifacts"
    with SqliteSchedulerStore(db).begin_read() as conn:
        run = conn.execute("SELECT run_id FROM scheduler_runs").fetchone()[0]
    expected = 12 if case == "independent" else terminal if case == "malformed" else None

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        assert report.inference_attempts == 1
        assert report.known_total_tokens == expected
        assert report.partial_attempts == int(case == "independent")
        assert report.unknown_attempts == int(expected is None)
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == (case != "malformed")
        assert ("invalid_cursor_usage_evidence" in report.diagnostics) == (case == "malformed")
        assert (tmp_path / "active-abort-send-count").read_text() == "1"
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute(
                """SELECT observation_id, publisher_attempt_id,source_digest FROM scheduler_usage_observations WHERE provider='cursor'"""
            ).fetchall()
            assert len(rows) == int(expected is not None)
            return rows

    rows = check(db)
    restarted = _restart_tick(git_repo, db, root)
    for _ in range(2):
        restarted.run_once()
        with restarted.store.begin_immediate() as conn:
            for row in conn.execute(
                "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid DESC"
            ).fetchall():
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row[0],
                    now=datetime.now(UTC),
                )
        assert check(db) == rows
        _backfill(db, root, conflicts=int(case == "independent"))
        assert check(db) == rows
    assert check(_reconstruct_sdk(db, root, tmp_path, case == "independent")) == rows


def _assert_interrupted_sdk(git_repo, run, db, root, terminal, counter, tmp_path):
    import sqlite3

    conflict = terminal == 8
    expected = 20 if terminal == 20 else 12

    def check(path):
        direct = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        assert direct.known_total_tokens == expected
        assert direct.inference_attempts == 1
        if terminal != 20:
            assert direct.partial_attempts == 1
        with sqlite3.connect(path) as conn:
            rows = conn.execute("""SELECT availability,source_format,source_digest,source_event_offsets,
                json_extract(native_payload,'$.total_tokens') FROM scheduler_usage_observations
                WHERE provider='cursor' ORDER BY rowid""").fetchall()
            assert [r[4] for r in rows] == ([12, 20] if terminal == 20 else [12])
            assert rows[0][0:2] == ("partial", "cursor-sdk-journal-usage-v1")
            assert len(json.loads(rows[0][3])) == 1
            assert rows[0] == original
        assert ("conflicting_cursor_usage_evidence" in direct.diagnostics) == conflict
        assert counter.read_text() == "1"

    with sqlite3.connect(db) as conn:
        original = conn.execute("""SELECT availability,source_format,source_digest,source_event_offsets,
                json_extract(native_payload,'$.total_tokens') FROM scheduler_usage_observations
                WHERE provider='cursor' ORDER BY rowid LIMIT 1""").fetchone()
    check(db)
    restarted = _restart_tick(git_repo, db, root)
    for _ in range(2):
        restarted.run_once()
        with restarted.store.begin_immediate() as conn:
            for row in conn.execute(
                "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid"
            ).fetchall():
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row[0],
                    now=datetime.now(UTC),
                )
        check(db)
    _backfill(db, root, conflicts=int(conflict))
    check(db)
    copy = tmp_path / "restored.db"
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
    check(copy)
    with sqlite3.connect(copy) as dst:
        dst.execute("DELETE FROM scheduler_usage_observations WHERE provider='cursor'")
        dst.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider='cursor'")
    from ai_dev_loop.scheduler.application.usage_backfill import (
        UsageBackfillRequest,
        run_usage_backfill,
    )

    run_usage_backfill(UsageBackfillRequest("apply", "all", None), db_path=copy, artifact_root=root)
    _backfill(copy, root, conflicts=int(conflict))
    check(copy)


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize("failed, gap", [(False, False), (True, False), (False, True)])
def test_r20_fallback_successor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, failed, gap
):

    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), usage(140), None if failed else usage(210)]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "success,success," + ("fail" if failed and role == "IMPLEMENTER" else "success"),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "findings,findings," + ("fail" if failed and role == "REVIEW" else "no_findings"),
    )
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    if gap:
        for _ in range(150):
            tick.run_once()
            if _values(tick.store, key) == [100, 40]:
                break
        assert _values(tick.store, key) == [100, 40]
        path = next((tmp_path / "private/sessions").glob("rollout-synthetic*"))
        write(path, task("unmeasured", None, at=datetime.now(UTC)))
    failure = "waiting_codex_review_retry" if role == "REVIEW" else "blocked"
    _run_until(tick, run, failure if failed else "completed", limit=200)
    expected = [100, 40, None if gap else 70]
    assert _values(tick.store, key) == expected
    _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch)


def _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch):
    import sqlite3

    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    copy = tmp_path / "restore.db"
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
        for table in (
            "codex_usage_active",
            "codex_usage_revisions",
            "codex_usage_boundaries",
            "usage_observations",
            "usage_attempt_facts",
        ):
            dst.execute("DELETE FROM scheduler_" + table)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent"))
    for path in (db, copy):
        _backfill(path, scheduler_paths["artifact_root"])
        assert _values(SqliteSchedulerStore(path), key) == expected
        known = [n for n in expected if n is not None]
        assert scheduler_usage(
            run, db_path=path, artifact_root=tmp_path / "absent"
        ).direct.known_total_tokens == (sum(known) if known else None)


def _reconstruct_sdk(db, root, tmp_path, conflict):
    import sqlite3

    from ai_dev_loop.scheduler.application.usage_backfill import (
        UsageBackfillRequest,
        run_usage_backfill,
    )

    copy = tmp_path / "rebuild.db"
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
        dst.execute("DELETE FROM scheduler_usage_observations WHERE provider='cursor'")
        dst.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider='cursor'")
    result = run_usage_backfill(
        UsageBackfillRequest("apply", "all", None), db_path=copy, artifact_root=root
    )
    assert result.conflicting == int(conflict)
    _backfill(copy, root, conflicts=int(conflict))
    return copy


@pytest.mark.parametrize("case", ["conflict", "stale", "exact"])
def test_r18_r21_r23_first_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case):
    sends = tmp_path / "send_count"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_REPLAY_END", "deadline")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps([_sdk(12)]))
    if case != "stale":
        monkeypatch.setenv(
            "FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(8 if case == "conflict" else 20))
        )
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="First useful read"
    )
    state = _tick_until_kind(tick, store, run, "blocked", limit=160)
    assert state.block_reason_kind == "cursor_sdk_reconciliation_failed"
    conflict = case == "conflict"

    def check(path, expected, complete=False):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "gone").direct
        assert report.known_total_tokens == expected
        assert report.inference_attempts == 1
        assert report.partial_attempts == int(not complete)
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        assert sends.read_text() == "1"

    def snapshot():
        with store.begin_read() as conn:
            fact = conn.execute(
                "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"
            ).fetchall()
            return fact, rows

    def repeat(attempt):
        with store.begin_immediate() as conn:
            store.mark_attempt_ingested(conn, attempt_id=attempt, now=datetime.now(UTC))

    expected = 20 if case == "exact" else 12
    check(db, expected)
    fact, original = snapshot()
    assert len(original) == 1
    source = fact["logical_attempt_id"]
    publisher = fact["publisher_attempt_id"]
    assert source != publisher == original[0]["publisher_attempt_id"]
    assert fact["settlement_status"] == ("conflict" if conflict else "settled")
    assert json.loads(fact["fact_payload"])["observation_ids"] == [original[0]["observation_id"]]
    for _ in range(2):
        repeat(publisher if case == "exact" else source)
        check(db, expected)
        assert snapshot() == (fact, original)
        _backfill(db, root, conflicts=int(conflict))
        assert snapshot() == (fact, original)
    check(_reconstruct_sdk(db, root, tmp_path, conflict), expected)
    monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
    assert tick._run_abort.abort_run(run).abort_persisted
    for _ in range(40):
        tick.run_once()
        with store.begin_read() as conn:
            if store.get_reservation_for_run(conn, run) is None:
                break
    else:
        pytest.fail("abort did not settle")
    for _ in range(2):
        repeat(source)
        repeat(publisher)
        check(db, 12 if conflict else 20, not conflict)
        _backfill(db, root, conflicts=int(conflict))
        assert snapshot()[1][0] == original[0]
        assert len(snapshot()[1]) == (1 if conflict else 2)
    check(_reconstruct_sdk(db, root, tmp_path, conflict), 12 if conflict else 20, not conflict)


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("case", ["conflict", "compatible", "absent"])
def test_r22_reasoning_delta(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, replay, case
):
    sends = tmp_path / "send_count"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    live = dict(_sdk(12), input_tokens=9, output_tokens=3, reasoning_tokens=2)
    terminal = dict(_sdk(20), input_tokens=17, output_tokens=3, reasoning_tokens=3)
    if case == "compatible":
        terminal.update(input_tokens=16, output_tokens=4)
    if case == "absent":
        del terminal["reasoning_tokens"]
    if replay:
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_JSON", json.dumps(live))
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(terminal))
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Reasoning delta"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)
    conflict = case == "conflict"

    def check(path):
        direct = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(r for r in direct.breakdowns if r.provider == "cursor")
        assert cursor.known_total_tokens == (12 if conflict else 20)
        assert cursor.coverage == ("partial" if conflict else "complete")
        assert ("conflicting_cursor_usage_evidence" in direct.diagnostics) == conflict
        assert (
            cursor.native_categories["reasoning_tokens"].known_total
            == dict(conflict=2, compatible=3, absent=None)[case]
        )
        assert sends.read_text() == "1"

    check(db)
    _backfill(db, root, conflicts=int(conflict))
    check(db)
    check(_reconstruct_sdk(db, root, tmp_path, conflict))


def _same_offset(sdk):
    sdk.write_text(
        sdk.read_text().replace(
            'offset=str(index), kind="sdk_message"', 'offset="2", kind="sdk_message"'
        )
    )


@pytest.mark.parametrize(
    "mode,case",
    [
        ("replay", "disagree"),
        ("replay", "agree"),
        ("lost", "disagree"),
        ("lost", "agree"),
        ("repeated_prefix", "decrease"),
        ("repeated_prefix", "increase"),
        ("repeated_prefix", "compatible"),
        *(
            (mode, case)
            for mode in ("direct", "replay", "cross", "split")
            for case in ("decrease", "increase", "compatible", "absent", "zero")
        ),
        *(
            (mode, case)
            for mode in ("direct", "replay", "overlap")
            for case in ("dup_first", "dup_last", "dup_zero", "dup_exact", "dup_conflict")
        ),
    ],
)
def test_r18_r22_r24_sdk_events(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode, case
):
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    bare = dict(_sdk(12), input_tokens=9, output_tokens=3)
    first = dict(bare, reasoning_tokens=2)
    events = [first, _sdk(8)]
    terminal = dict(_sdk(20), input_tokens=17, output_tokens=3)
    conflict = case in ("disagree", "decrease", "increase", "dup_conflict")
    expected = 20
    reasoning = None
    if case in ("disagree", "agree"):
        events = [_sdk(12)]
        terminal = _sdk(18 if conflict else 20)
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        expected = 12 if conflict else 20
    elif case.startswith("dup_"):
        reasoning = 0 if case == "dup_zero" else 2
        first.update(reasoning_tokens=reasoning)
        events = [first, bare]
        if case == "dup_last":
            events.reverse()
        if case == "dup_exact":
            events = [first, first]
        if case == "dup_conflict":
            events = [first, dict(first, reasoning_tokens=1)]
        terminal = first
        expected = None if conflict and mode != "overlap" else 12
    elif case != "absent":
        if case == "zero":
            first["reasoning_tokens"] = 0
        terminal["reasoning_tokens"] = {"zero": 0, "decrease": 1, "increase": 3, "compatible": 2}[
            case
        ]
        if not conflict:
            reasoning = terminal["reasoning_tokens"]
    if mode != "direct":
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    live = events if mode in ("direct", "cross") else []
    replay = events if mode in ("replay", "lost") else []
    if mode == "lost":
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    if mode == "repeated_prefix":
        live, replay = events[:1], events
    if mode == "overlap":
        live, replay = events[:1], events[1:]
    if mode == "split":
        live, replay = events[:1], events[1:]
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps(live))
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps(replay))
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(terminal))
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="SDK events"
    )
    if case.startswith("dup_") and mode != "overlap":
        _same_offset(tmp_path / "fake-sdk-sdk-events/cursor_sdk.py")
    _tick_until_kind(tick, store, run, "completed", limit=160)

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(b for b in report.breakdowns if b.provider == "cursor")
        assert cursor.inference_attempts == 1
        assert cursor.known_total_tokens == expected
        assert cursor.coverage == (
            "unknown" if expected is None else "partial" if conflict else "complete"
        )
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        if expected is not None:
            assert cursor.native_categories["reasoning_tokens"].known_total == reasoning
        assert sends.read_text() == "1"

    check(db)
    if expected is None:
        _backfill(db, root)
        check(db)
        check(_reconstruct_sdk(db, root, tmp_path, False))
        return

    def snapshot():
        with store.begin_read() as conn:
            return conn.execute(
                "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
            ).fetchone(), conn.execute(
                "SELECT * FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"
            ).fetchall()

    fact, rows = snapshot()
    assert rows and rows[-1]["publisher_attempt_id"] == fact["publisher_attempt_id"]
    assert (fact["publisher_attempt_id"] != fact["logical_attempt_id"]) == (
        mode != "direct" and not (mode in ("cross", "overlap") and conflict)
    )
    assert fact["settlement_status"] == ("conflict" if conflict else "settled")
    for _ in range(2):
        with store.begin_immediate() as conn:
            if case in ("disagree", "agree"):
                store.mark_attempt_ingested(
                    conn, attempt_id=fact["logical_attempt_id"], now=datetime.now(UTC)
                )
            store.mark_attempt_ingested(
                conn, attempt_id=fact["publisher_attempt_id"], now=datetime.now(UTC)
            )
        _backfill(db, root, conflicts=int(conflict))
        check(db)
        assert snapshot() == (fact, rows)
    restored = _reconstruct_sdk(db, root, tmp_path, conflict)
    check(restored)
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    with SqliteSchedulerStore.open_readonly(restored).begin_read() as conn:
        imported = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()
        assert imported["publisher_attempt_id"] == fact["publisher_attempt_id"]
        assert imported["settlement_status"] == fact["settlement_status"]
        assert (
            conn.execute(
                "SELECT source_digest FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
            == rows[-1]["source_digest"]
        )


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize(
    "case",
    [
        "truncated",
        "malformed",
        "repeated",
        "launch_lf",
        "launch_tail",
        "clean_launch_lf",
        "clean_launch_tail",
        "clean_truncated",
        "clean_repeated",
        "bootstrap",
        "bootstrap_failed",
        "bootstrap_gap",
        "bootstrap_implicit",
    ],
)
def test_r01_r20_launch_evidence(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case
):
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, [100, 140])
    bootstrap = case.startswith("bootstrap")
    failed = case == "bootstrap_failed"
    if bootstrap:
        if case != "bootstrap_implicit":
            monkeypatch.setenv("EXPLICIT_TURN", "1")
        monkeypatch.setenv("NO_BOOTSTRAP", "1")
    else:
        monkeypatch.setenv("NO_MARKERS", "1")
        if case.endswith("repeated"):
            monkeypatch.setenv("REPEAT_START", "1")
        elif "launch_" not in case:
            monkeypatch.setenv("BAD_SUFFIX", "not json\n" if case == "malformed" else '{"type":')
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None if failed else usage(140)]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "success," + ("fail" if failed and role == "IMPLEMENTER" else "success"),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "findings," + ("fail" if failed and role == "REVIEW" else "no_findings"),
    )
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    clean = case.startswith("clean_")
    if (not bootstrap and not clean) or case == "bootstrap_gap" or "launch_" in case:
        for _ in range(120):
            tick.run_once()
            if _values(tick.store, key) == [100]:
                break
        assert _values(tick.store, key) == [100]
        path = next((tmp_path / "private/sessions").glob("rollout-synthetic*"))
        if not clean:
            write(path, task("other", None if bootstrap else 130, at=datetime.now(UTC)))
        if "launch_" in case:
            with path.open("ab") as stream:
                stream.write(b'{"type":' + (b"\n" if case.endswith("_lf") else b""))
    failure = "waiting_codex_review_retry" if role == "REVIEW" else "blocked"
    _run_until(tick, run, failure if failed else "completed", limit=160)
    expected = [100, 40 if clean or case in ("bootstrap", "bootstrap_failed") else None]
    assert _values(tick.store, key) == expected
    assert _cli(run)["direct"]["known_total_tokens"] == sum(n or 0 for n in expected)
    _replay_codex(tick)
    assert _values(tick.store, key) == expected
    with tick.store.begin_immediate() as conn:
        rows = conn.execute("SELECT * FROM scheduler_usage_observations ORDER BY rowid").fetchall()
        for row in rows:
            settle_ingested_attempt_usage(
                tick.store,
                tick.artifacts,
                conn,
                attempt_id=row["publisher_attempt_id"],
                now=datetime.now(UTC),
            )
        assert (
            rows
            == conn.execute("SELECT * FROM scheduler_usage_observations ORDER BY rowid").fetchall()
        )
    _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch)


def _replay_codex(tick):
    with tick.store.begin_immediate() as conn:
        attempts = conn.execute(
            "SELECT attempt_id FROM scheduler_attempts WHERE component in ('codex','codex_implementer') ORDER BY rowid DESC"
        ).fetchall()
        for attempt in attempts:
            settle_ingested_attempt_usage(
                tick.store, tick.artifacts, conn, attempt_id=attempt[0], now=datetime.now(UTC)
            )


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize(
    "case",
    ["gap", "repeat", "prefix", "measured", "open", "marked", "marked_prefix", "global_close"],
)
def test_r25_retry_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case):
    import sqlite3

    from ai_dev_loop.scheduler.application.review_retry import ReviewRetryService
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, [100, 140, 210, 240])
    impl = role == "IMPLEMENTER"
    if case == "open":
        monkeypatch.setenv("OPEN_FAILURE", "1")
    elif case == "global_close":
        monkeypatch.setenv("EXPLICIT_TURN", "1")
        monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    elif case.startswith("marked"):
        monkeypatch.setenv("NO_TARGET", "1")
        monkeypatch.setenv("EXPLICIT_TURN", "1")
    elif case != "measured":
        monkeypatch.setenv("SILENT_FAILURE", "1")
    if case in ("prefix", "marked_prefix"):
        monkeypatch.setenv("RETRY_PREFIX", "1")
    if case == "repeat":
        monkeypatch.setenv("DUP_LAST", json.dumps([usage(n) for n in (100, 140, 210, 240)]))
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210), usage(240)]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "success,fail,success,success" if impl else "success,success,success",
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "findings,findings,no_findings" if impl else "findings,fail,findings,no_findings",
    )
    run = _submit(git_repo, scheduler_paths, max_reviews=5)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "blocked" if impl else "waiting_codex_review_retry", limit=160)
    if impl:
        successor = (
            ImplementerRetryService(tick.store, tick.artifacts, now_factory=_Clock())
            .retry(run, force=True)
            .run_id
        )
    else:
        successor = (
            ReviewRetryService(tick.store, tick.artifacts, now_factory=_Clock()).retry(run).run_id
        )
    restarted = _tick(git_repo, scheduler_paths)
    _run_until(restarted, successor, "completed", limit=200)
    key = "implementer" if impl else "reviewer"
    expected = {
        "gap": [100, None, None, 30],
        "repeat": [100, None, None, 30],
        "prefix": [100, None, 60, 30],
        "measured": [100, 40, 70, 30],
        "open": [100, 40, 60, 30],
        "marked": [100, None, None, 30],
        "marked_prefix": [100, None, 60, 30],
        "global_close": [100, None, 70, 30],
    }[case]

    def check(path):
        assert _values(SqliteSchedulerStore(path), key) == expected
        report = scheduler_usage(successor, db_path=path, artifact_root=tmp_path / "absent")
        assert report.direct.known_total_tokens == sum(
            n or 0 for n in (expected[2:] if impl else expected)
        )
        partial = int(case in ("prefix", "open", "marked_prefix"))
        assert report.direct.partial_attempts == partial + int(not impl and case == "open")
        assert report.recovery_lineage.partial_attempts == partial + int(case == "open")
        assert report.recovery_lineage.known_total_tokens == sum(n or 0 for n in expected)

    check(db)
    _replay_codex(restarted)
    check(db)
    copy = tmp_path / "rebuilt.db"
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
        for table in (
            "codex_usage_active",
            "codex_usage_revisions",
            "codex_usage_boundaries",
            "usage_observations",
            "usage_attempt_facts",
        ):
            dst.execute("DELETE FROM scheduler_" + table)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent"))
    for path in (db, copy):
        _backfill(path, scheduler_paths["artifact_root"])
        check(path)


@pytest.mark.parametrize("overlap", [False, True])
def test_r26_rebuild_revisions(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, overlap):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_REPLAY_END", "deadline")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps([_sdk(12)]))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON",
        json.dumps([_sdk(12), _sdk(8)] if overlap else [_sdk(8)]),
    )
    if not overlap:
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Rebuild SDK"
    )
    assert (
        _tick_until_kind(tick, store, run, "blocked", limit=160).block_reason_kind
        == "cursor_sdk_reconciliation_failed"
    )

    def snapshot(path):
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            fact = conn.execute(
                """SELECT publisher_attempt_id,source_paths,source_digests,fact_payload,
                          settlement_status,import_origin,completion_fence_id,binding_kind,binding_sha256
                   FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
            ).fetchone()
            rows = conn.execute(
                """SELECT observation_id,native_key,publisher_attempt_id,source_relative_path,
                          source_digest,source_event_offsets,availability,native_payload,payload_sha256,
                          import_origin,completion_fence_id,binding_kind,binding_sha256,
                          json_remove(provenance_json,'$.verified_at')
                   FROM scheduler_usage_observations WHERE provider='cursor' ORDER BY rowid"""
            ).fetchall()
            return fact, rows

    def check(path, total, partial):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        assert (
            report.inference_attempts == 1
            and report.known_total_tokens == total
            and report.partial_attempts == partial
        )
        assert not any("conflict" in code for code in report.diagnostics)
        assert sends.read_text() == "1"

    check(db, 20, 1)
    fact, original = snapshot(db)
    assert len(original) == 2
    assert [json.loads(row["native_payload"])["total_tokens"] for row in original] == [12, 20]
    assert json.loads(fact["source_paths"]) == [row["source_relative_path"] for row in original]
    assert json.loads(fact["source_digests"]) == [row["source_digest"] for row in original]
    copy = _reconstruct_sdk(db, root, tmp_path, False)
    check(copy, 20, 1)
    restarted = _restart_tick(git_repo, copy, root)
    for publications in (original, original[::-1]):
        with restarted.store.begin_immediate() as conn:
            for row in publications:
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row["publisher_attempt_id"],
                    now=datetime.now(UTC),
                )
        check(copy, 20, 1)
        assert snapshot(copy) == (fact, original)
        _backfill(copy, root)
    monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(30)))
    assert restarted._run_abort.abort_run(run).abort_persisted
    for _ in range(50):
        restarted.run_once()
        with restarted.store.begin_read() as conn:
            if restarted.store.get_reservation_for_run(conn, run) is None:
                break
    else:
        pytest.fail("abort did not settle")
    check(copy, 30, 0)
    end, history = snapshot(copy)
    assert history[:2] == original and len(history) == 3
    after = tmp_path / "after"
    after.mkdir()
    rebuilt = _reconstruct_sdk(copy, root, after, False)
    assert snapshot(rebuilt) == (end, history)
    check(rebuilt, 30, 0)


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("case", ["conflict", "malformed", "compatible", "zero"])
def test_r27_independent_offsets(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, replay, reverse, case
):
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    if replay:
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    events = [
        _sdk(8),
        {
            "conflict": _sdk(7),
            "malformed": {"total_tokens": 8},
            "compatible": _sdk(8),
            "zero": dict(_sdk(8), reasoning_tokens=0),
        }[case],
    ]
    if reverse:
        events.reverse()
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_" + ("REPLAY" if replay else "STREAM") + "_USAGE_SEQUENCE_JSON",
        json.dumps([_sdk(12), *events]),
    )
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Separate offsets"
    )
    _duplicate_second(tmp_path / "fake-sdk-separate-offsets/cursor_sdk.py")
    _tick_until_kind(tick, store, run, "completed", limit=160)
    conflict = case in ("conflict", "malformed")

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(b for b in report.breakdowns if b.provider == "cursor")
        assert cursor.known_total_tokens == (12 if conflict else 20)
        assert cursor.coverage == "partial" and cursor.inference_attempts == 1
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        assert ("invalid_cursor_usage_evidence" in report.diagnostics) == (case == "malformed")
        assert sends.read_text() == "1"

    check(db)
    with store.begin_read() as conn:
        original = conn.execute(
            "SELECT * FROM scheduler_usage_observations WHERE provider='cursor'"
        ).fetchone()
        assert len(json.loads(original["source_event_offsets"])) == (1 if conflict else 2)
    for _ in range(2):
        with store.begin_immediate() as conn:
            store.mark_attempt_ingested(
                conn, attempt_id=original["publisher_attempt_id"], now=datetime.now(UTC)
            )
        _backfill(db, root, conflicts=int(conflict))
        check(db)
        with store.begin_read() as conn:
            assert conn.execute(
                "SELECT * FROM scheduler_usage_observations WHERE provider='cursor'"
            ).fetchall() == [original]
    check(_reconstruct_sdk(db, root, tmp_path, conflict))


def _duplicate_second(sdk):
    sdk.write_text(
        sdk.read_text().replace(
            'offset=str(index), kind="sdk_message"', 'offset=str(min(index,3)), kind="sdk_message"'
        )
    )


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize("case", ["external", "mismatch", "clean"])
@pytest.mark.parametrize(
    "tail,duplicate",
    [
        (False, False),
        (True, False),
        (False, True),
        (True, True),
        ("malformed", False),
        ("malformed", True),
        ("nopayload", False),
        ("notimestamp", False),
    ],
)
def test_r01_partial_window(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case, tail, duplicate
):
    _with_rollouts(
        fake_clis, monkeypatch, tmp_path, role, [100, 130 if case == "mismatch" else 140]
    )
    if case == "external":
        monkeypatch.setenv("EXTERNAL_DELTA", "1")
    if tail in ("nopayload", "notimestamp"):
        record = {"type": "event_msg"}
        if tail == "notimestamp":
            record["payload"] = {"type": "token_count", "info": {"total_token_usage": usage(150)}}
        monkeypatch.setenv("BROKEN_RECORD", json.dumps(record))
    elif tail:
        monkeypatch.setenv("TRUNCATED_TAIL", "1")
    if tail == "malformed":
        monkeypatch.setenv("MALFORMED_LINE", "1")
    if duplicate:
        monkeypatch.setenv("DUPLICATE_START", "1")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON", json.dumps([usage(100), usage(140)])
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed", limit=160)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    contribution = (
        40 if case == "clean" else 10 if case == "external" and not (tail or duplicate) else None
    )
    expected = [100, contribution]
    for _ in range(2):
        assert _values(tick.store, key) == expected
        direct = _cli(run)["direct"]
        assert direct["partial_attempts"] == int(contribution == 10)
        if case == "mismatch":
            assert "codex_rollout_conflict" in direct["diagnostics"]
        elif case == "external" and (tail or duplicate):
            assert "codex_rollout_attribution_gap" in direct["diagnostics"]
        _replay_codex(tick)
    _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "conflict_only",
        "conflict_abort",
        "conflict_empty",
        "conflict_abort_empty",
        "invalid_repeat",
        "only_wait",
        "only_get",
        "only_absent",
        "invalid_split",
        "invalid_first",
        "invalid_cumulative",
    ],
)
def test_r17_r18_recovered_diagnostics(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case
):
    import sqlite3

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    conflict = case.startswith("conflict_")
    later = case.startswith("conflict_abort")
    empty = case.endswith("_empty")
    only = case.startswith("only_")
    repeat = case == "invalid_repeat" or only
    split = case == "invalid_split"
    standalone = case == "invalid_cumulative"
    live = [_sdk(12)] if (conflict and not empty) or split or repeat else []
    replay = [_sdk(8)] if split else [] if conflict or standalone else [_sdk(12)]
    if later:
        # A failed replay permits a later abort read. As for contradictory
        # totals, these incompatible duplicates publish only a conflict.
        replay = [_sdk(8), _sdk(7)]
        monkeypatch.setenv("FAKE_REPLAY_END", "error")
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
    if split:
        monkeypatch.setenv("FAKE_REPLAY_START", "3")
    if conflict or standalone:
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", json.dumps(live))
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps(replay))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(18) if conflict else {"total_tokens": 20})
    )
    if only:
        monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
        if case != "only_wait":
            monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON")
        if case == "only_get":
            monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps({"total_tokens": 20}))
    if lost:
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Recovery diagnostics"
    )
    if later:
        _same_offset(tmp_path / "fake-sdk-recovery-diagnostics/cursor_sdk.py")
    state = _tick_until_kind(tick, store, run, "blocked" if later else "completed", limit=160)
    if later:
        assert state.block_reason_kind == "cursor_sdk_native_unavailable"
    expected = [] if empty else [12, 20] if split else [20] if standalone else [12]

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "gone").direct
        cursor = next(b for b in report.breakdowns if b.provider == "cursor")
        assert cursor.known_total_tokens == (expected[-1] if expected else None)
        assert (
            cursor.coverage == ("unknown" if empty else "partial")
            and cursor.inference_attempts == 1
        )
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        assert ("invalid_cursor_usage_evidence" in report.diagnostics) == (
            not conflict and case != "only_absent"
        )
        assert sends.read_text() == "1"
        with sqlite3.connect(path) as conn:
            rows = conn.execute("""SELECT observation_id, publisher_attempt_id, source_digest, availability,
                source_relative_path, source_dispatch_id, binding_sha256, import_origin, completion_fence_id,
                json_extract(native_payload,'$.total_tokens') FROM scheduler_usage_observations
                WHERE provider='cursor' ORDER BY rowid""").fetchall()
            assert [r[-1] for r in rows] == expected
            assert all(r[3] == "partial" for r in rows)
            fact = conn.execute("""SELECT logical_attempt_id,publisher_attempt_id,settlement_status
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'""").fetchone()
            if not empty:
                assert fact[1] == rows[-1][1] and (fact[0] == fact[1]) == (conflict or repeat)
            else:
                assert fact[0] == fact[1]
            assert fact[2] == ("conflict" if conflict and rows else "settled")
            return rows

    rows = check(db)
    if conflict or only:
        import hashlib

        from ai_dev_loop.scheduler.domain.cursor_contract import cursor_sdk_attempt_metadata_rel
        from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1

        def read_record():
            with store.begin_read() as conn:
                path, digest = conn.execute(
                    """SELECT result_artifact_path, result_sha256
                    FROM scheduler_cursor_sdk_reconciliations WHERE run_id=?""",
                    (run,),
                ).fetchone()
            return CursorSdkReconciliationRecordV1.model_validate_json(
                tick.artifacts.read_verified_bytes(run, path, expected_sha256=digest)
            )

        record = read_record()
        assert not record.usage_observation_sha256
        if empty:
            with store.begin_read() as conn:
                assert (
                    record.source_attempt_id
                    == conn.execute(
                        "SELECT logical_attempt_id FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
                    ).fetchone()[0]
                )
        else:
            assert record.source_attempt_id == rows[0][1]
        metadata = tick.artifacts.run_root(run) / cursor_sdk_attempt_metadata_rel(
            1, record.reconciliation_attempt_id
        )
        digest = hashlib.sha256(metadata.read_bytes()).hexdigest()
        if conflict:
            assert record.usage_conflict_metadata_sha256 == digest
        elif case == "only_absent":
            assert record.usage_invalid_metadata_sha256 is None
        else:
            assert record.usage_invalid_metadata_sha256 == digest
            assert record.usage_conflict_metadata_sha256 is None
            for field in ("usage_observation_sha256", "usage_conflict_metadata_sha256"):
                with pytest.raises(ValueError, match="diagnostic-only"):
                    CursorSdkReconciliationRecordV1.model_validate(
                        {**record.model_dump(), field: digest}
                    )
        if later:
            monkeypatch.delenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", raising=False)
            monkeypatch.delenv("FAKE_REPLAY_END")
            assert tick._run_abort.abort_run(run).abort_persisted
            for _ in range(40):
                tick.run_once()
                with store.begin_read() as conn:
                    if store.get_reservation_for_run(conn, run) is None:
                        break
            else:
                pytest.fail("abort read did not settle")
            confirmation = read_record()
            assert (
                confirmation.outcome == "abort_reconciled" and confirmation.usage_observation_sha256
            )
            assert confirmation.native_run_id == record.native_run_id
            assert confirmation.reconciliation_attempt_id != record.reconciliation_attempt_id
            assert check(db) == rows

    def replay_reverse(restarted):
        with restarted.store.begin_immediate() as conn:
            for row in conn.execute(
                "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid DESC"
            ).fetchall():
                settle_ingested_attempt_usage(
                    restarted.store,
                    restarted.artifacts,
                    conn,
                    attempt_id=row[0],
                    now=datetime.now(UTC),
                )

    restarted = _restart_tick(git_repo, db, root)
    for _ in range(2):
        restarted.run_once()
        replay_reverse(restarted)
        assert check(db) == rows
        _backfill(db, root, conflicts=int(conflict and not empty))
        assert check(db) == rows
    copy = _reconstruct_sdk(db, root, tmp_path, conflict and not empty)
    assert check(copy) == rows
    replay_reverse(_restart_tick(git_repo, copy, root))
    assert check(copy) == rows

    if lost and case in ("only_wait", "only_get"):
        import shutil

        # Alter only a disposable copy. An equally malformed replacement
        # cannot establish the original publisher's diagnosis.
        altered = tmp_path / "altered"
        altered.mkdir()
        cloned = shutil.copytree(root, altered / "artifacts")
        other = cloned / metadata.relative_to(root)
        other.write_bytes(other.read_bytes() + b" ")
        rebuilt = _reconstruct_sdk(db, cloned, altered, False)
        report = scheduler_usage(run, db_path=rebuilt, artifact_root=tmp_path / "gone").direct
        assert "invalid_cursor_usage_evidence" not in report.diagnostics
        assert "cursor_usage_checkpoint_invalid" in report.diagnostics
        assert report.known_total_tokens == 12
        assert sends.read_text() == "1"


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize("bootstrap", [False, True])
@pytest.mark.parametrize("case", ["foreign", "intermediate", "measured", "unchanged"])
def test_r01_after_close(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, bootstrap, case
):
    totals = [140] if bootstrap else [100, 140]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, totals)
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if case != "measured":
        monkeypatch.setenv("NO_BOOTSTRAP" if bootstrap else "NO_TARGET", "1")
    prior = 0 if bootstrap else 100
    external = {"foreign": 140, "intermediate": 130, "unchanged": prior, "measured": 180}[case]
    monkeypatch.setenv(
        "AFTER_CLOSE",
        json.dumps(dict(total_token_usage=usage(external), last_token_usage=usage(40))),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON", json.dumps([usage(n) for n in totals])
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success" if bootstrap else "success,success"
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE", "no_findings" if bootstrap else "findings,no_findings"
    )
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed", limit=160)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    gap = case in ("foreign", "intermediate")
    expected = totals[:-1] + [None if gap else 140 - prior]
    for _ in range(2):
        assert _values(tick.store, key) == expected
        direct = _cli(run)["direct"]
        assert direct["known_total_tokens"] == ((prior or None) if gap else 140)
        assert ("codex_rollout_global_gap" in direct["diagnostics"]) == gap
        _replay_codex(tick)
    _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("case", ["adopt", "invalid_event", "absent_event"])
def test_r17_first_total(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", "[]")
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON",
        json.dumps([{"total_tokens": 8}] if case == "invalid_event" else []),
    )
    adopt = case == "adopt"
    if adopt:
        monkeypatch.setenv("FAKE_REPLAY_END", "error")
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps({"total_tokens": 20} if adopt else _sdk(20))
    )
    if lost:
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="First SDK total"
    )
    state = _tick_until_kind(tick, store, run, "blocked" if adopt else "completed", limit=160)

    def check(path, pending=False):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.inference_attempts == 1 and sends.read_text() == "1"
        assert cursor.known_total_tokens == (None if pending else 20)
        assert cursor.coverage == (
            "unknown" if pending else "partial" if case == "invalid_event" else "complete"
        )
        assert ("invalid_cursor_usage_evidence" in report.diagnostics) == (case != "absent_event")
        assert not any("conflict" in code for code in report.diagnostics)
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute("""SELECT observation_id, publisher_attempt_id,source_dispatch_id,
                 source_relative_path, source_digest, source_event_offsets, availability, payload_sha256,
                 import_origin,completion_fence_id,binding_sha256,json_remove(provenance_json,'$.verified_at')
                 FROM scheduler_usage_observations WHERE provider='cursor'""").fetchall()
            assert len(rows) == int(not pending)
            if pending:
                return None
            fact = conn.execute("""SELECT logical_attempt_id,publisher_attempt_id,source_paths,source_digests,
                coverage,settlement_status,import_origin,diagnostic_codes,completion_fence_id,binding_sha256
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'""").fetchone()
            assert (
                fact["logical_attempt_id"]
                != fact["publisher_attempt_id"]
                == rows[0]["publisher_attempt_id"]
            )
            assert fact["import_origin"] == rows[0]["import_origin"] == "reconciliation"
            assert json.loads(rows[0]["source_event_offsets"]) == []
            assert json.loads(fact["source_digests"]) == [rows[0]["source_digest"]]
            assert fact["coverage"] == cursor.coverage and fact["settlement_status"] == "settled"
            return fact, rows

    if adopt:
        assert state.block_reason_kind == "cursor_sdk_native_unavailable"
        check(db, True)
        with store.begin_read() as conn:
            assert store.get_reservation_for_run(conn, run) is not None
        monkeypatch.delenv("FAKE_REPLAY_END")
        monkeypatch.delenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", raising=False)
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        assert tick._run_abort.abort_run(run).abort_persisted
        for _ in range(40):
            tick.run_once()
            with store.begin_read() as conn:
                if store.get_reservation_for_run(conn, run) is None:
                    break
        else:
            pytest.fail("abort did not settle")
    with store.begin_read() as conn:
        assert store.get_reservation_for_run(conn, run) is None
    original = check(db)
    copy = _reconstruct_sdk(db, root, tmp_path, False)
    for path in (db, copy):
        assert check(path) == original
        restarted = _restart_tick(git_repo, path, root)
        for _ in range(2):
            restarted.run_once()
            with restarted.store.begin_immediate() as conn:
                for row in conn.execute(
                    "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid DESC"
                ).fetchall():
                    settle_ingested_attempt_usage(
                        restarted.store,
                        restarted.artifacts,
                        conn,
                        attempt_id=row[0],
                        now=datetime.now(UTC),
                    )
            assert check(path) == original
            _backfill(path, root)
            assert check(path) == original

    if lost and case == "invalid_event":
        import shutil

        altered = tmp_path / "altered"
        altered.mkdir()
        cloned = shutil.copytree(root, altered / "artifacts")
        metadata = tick.artifacts.run_root(run) / original[1][0]["source_relative_path"]
        other = cloned / metadata.relative_to(root)
        other.write_bytes(other.read_bytes() + b" ")
        rebuilt = _reconstruct_sdk(db, cloned, altered, False)
        report = scheduler_usage(run, db_path=rebuilt, artifact_root=tmp_path / "gone").direct
        assert "invalid_cursor_usage_evidence" not in report.diagnostics
        assert "usage_observation_integrity_error" in report.diagnostics
        assert report.known_total_tokens is None
        assert sends.read_text() == "1"


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize(
    "case",
    ["zeros", "zeros_last", "quota", "quota_last", "external", "absent"],
)
def test_r14_bootstrap_zero_quota(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case
):
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, [140])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if case.startswith("zeros") or case.startswith("quota"):
        monkeypatch.setenv("ZERO_QUOTA", "1")
    if case == "external":
        monkeypatch.setenv("EXTERNAL_BEFORE", "130")
    if case.endswith("_last") or case == "external":
        monkeypatch.setenv("LAST_USAGE", "10")
    if case == "absent":
        monkeypatch.setenv("ZERO_QUOTA", "1")
        monkeypatch.setenv("NO_BOOTSTRAP", "1")
    quota = case.startswith("quota")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([None if quota or case == "absent" else usage(140)]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "usage_limit" if quota and role == "IMPLEMENTER" else "success",
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "usage_limit" if quota and role == "REVIEW" else "no_findings",
    )
    run = _submit(git_repo, scheduler_paths)
    db = scheduler_paths["db_path"]
    start_run(run, db_path=db)
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "waiting_codex_capacity" if quota else "completed", limit=160)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    expected = [None] if case == "absent" else [10] if case == "external" else [140]
    for _ in range(2):
        assert _values(tick.store, key) == expected
        direct = _cli(run)["direct"]
        known = [n for n in expected if n is not None]
        assert direct["known_total_tokens"] == (sum(known) if known else None)
        if case == "absent":
            assert direct["coverage"] == "unknown"
        _replay_codex(tick)
    if case == "absent":
        import sqlite3

        from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

        copy = tmp_path / "restore.db"
        with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
            src.backup(dst)
            for table in (
                "codex_usage_active",
                "codex_usage_revisions",
                "codex_usage_boundaries",
                "usage_observations",
                "usage_attempt_facts",
            ):
                dst.execute("DELETE FROM scheduler_" + table)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "absent"))
        for path in (db, copy):
            _backfill(path, scheduler_paths["artifact_root"])
            report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
            assert report.known_total_tokens is None and report.coverage == "unknown"
            assert all(value is None for value in _values(SqliteSchedulerStore(path), key))
        return
    _reconstruct_codex(db, run, key, expected, scheduler_paths, tmp_path, monkeypatch)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize(
    "case",
    [
        "sanitized_reasoning",
        "malformed_required",
        "invalid_numeric_reasoning",
        "contradictory",
        "omitted_reasoning",
        "zero_reasoning",
    ],
)
def test_r17_sanitized_terminal(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case
):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", "[]")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
    monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
    wait = {
        "sanitized_reasoning": {**_sdk(18), "reasoning_tokens": "unknown"},
        "malformed_required": {"total_tokens": 18},
        "invalid_numeric_reasoning": {**_sdk(20), "reasoning_tokens": 21},
        "contradictory": _sdk(18),
        "omitted_reasoning": _sdk(20),
        "zero_reasoning": {**_sdk(20), "reasoning_tokens": 0},
    }[case]
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(wait))
    if lost:
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Sanitized terminal"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)
    invalid = case in (
        "sanitized_reasoning",
        "malformed_required",
        "invalid_numeric_reasoning",
    )
    conflict = case == "contradictory"
    expected = None if conflict else 20
    coverage = "unknown" if conflict else "partial" if invalid else "complete"

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.inference_attempts == 1 and sends.read_text() == "1"
        assert cursor.known_total_tokens == expected
        assert cursor.coverage == coverage
        assert ("invalid_cursor_usage_evidence" in report.diagnostics) == invalid
        assert ("conflicting_cursor_usage_evidence" in report.diagnostics) == conflict
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute(
                """SELECT observation_id, publisher_attempt_id, source_dispatch_id,
                 source_relative_path, source_digest, availability, payload_sha256,
                 import_origin, completion_fence_id, binding_sha256,
                 json_extract(native_payload,'$.total_tokens')
                 FROM scheduler_usage_observations WHERE provider='cursor'"""
            ).fetchall()
            assert len(rows) == (0 if conflict else 1)
            if conflict:
                return None
            assert rows[0]["availability"] == ("partial" if invalid else "known")
            fact = conn.execute(
                """SELECT logical_attempt_id, publisher_attempt_id, coverage,
                settlement_status, import_origin, diagnostic_codes
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
            ).fetchone()
            assert fact["coverage"] == coverage
            assert fact["settlement_status"] == "settled"
            return fact, rows

    original = check(db)
    for path in tick.artifacts.run_root(run).rglob("sdk-metadata.json"):
        assert "unknown" not in path.read_text(encoding="utf-8")
    # Empty streams keep a conflict diagnostic without a numeric observation,
    # so backfill reports no conflicting reconstruction of a prior total.
    copy = _reconstruct_sdk(db, root, tmp_path, False)
    for path in (db, copy):
        assert check(path) == original
        restarted = _restart_tick(git_repo, path, root)
        for _ in range(2):
            restarted.run_once()
            with restarted.store.begin_immediate() as conn:
                for row in conn.execute(
                    "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid DESC"
                ).fetchall():
                    settle_ingested_attempt_usage(
                        restarted.store,
                        restarted.artifacts,
                        conn,
                        attempt_id=row[0],
                        now=datetime.now(UTC),
                    )
            assert check(path) == original
            _backfill(path, root)
            assert check(path) == original


def _sdk_recovery_cycle(db, root, git_repo, original, check, sends, tmp_path):
    copy = _reconstruct_sdk(db, root, tmp_path, False)
    for path in (db, copy):
        assert check(path) == original
        restarted = _restart_tick(git_repo, path, root)
        for _ in range(2):
            restarted.run_once()
            with restarted.store.begin_immediate() as conn:
                for row in conn.execute(
                    "SELECT attempt_id FROM scheduler_attempts WHERE component='cursor' ORDER BY rowid DESC"
                ).fetchall():
                    settle_ingested_attempt_usage(
                        restarted.store,
                        restarted.artifacts,
                        conn,
                        attempt_id=row[0],
                        now=datetime.now(UTC),
                    )
            assert check(path) == original
            _backfill(path, root)
            assert check(path) == original
    assert sends.read_text() == "1"


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("invalid", [False, 0.0])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("stream", [False, True])
def test_r17_equal_terminal_types(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, invalid, reverse, stream
):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    valid = {**_sdk(20), "reasoning_tokens": 0}
    broken = {**_sdk(20), "reasoning_tokens": invalid}
    monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(broken if reverse else valid))
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(valid if reverse else broken))
    event = json.dumps([_sdk(12)] if stream else [])
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", "[]")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", event)
    if lost:
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Equal terminal types"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.inference_attempts == 1 and sends.read_text() == "1"
        assert cursor.known_total_tokens == 20
        assert cursor.coverage == "partial"
        assert "invalid_cursor_usage_evidence" in report.diagnostics
        assert "conflicting_cursor_usage_evidence" not in report.diagnostics
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute(
                """SELECT observation_id, publisher_attempt_id, source_dispatch_id,
                 source_relative_path, source_digest, availability, payload_sha256,
                 import_origin, completion_fence_id, binding_sha256,
                 json_extract(native_payload,'$.total_tokens')
                 FROM scheduler_usage_observations WHERE provider='cursor'"""
            ).fetchall()
            assert len(rows) == 1 and rows[0]["availability"] == "partial"
            fact = conn.execute(
                """SELECT logical_attempt_id, publisher_attempt_id, coverage,
                settlement_status, import_origin, diagnostic_codes
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
            ).fetchone()
            assert fact["coverage"] == "partial" and fact["settlement_status"] == "settled"
            assert fact["publisher_attempt_id"] == rows[0]["publisher_attempt_id"]
            return fact, rows

    original = check(db)
    for path in tick.artifacts.run_root(run).rglob("sdk-metadata.json"):
        assert "unknown" not in path.read_text(encoding="utf-8")
    _sdk_recovery_cycle(db, root, git_repo, original, check, sends, tmp_path)


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize("case", ["alone", "independent", "malformed_only"])
def test_r28_sanitized_stream_rejection(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, live, case
):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    malformed = {**_sdk(12 if case == "malformed_only" else 30), "reasoning_tokens": "unknown"}
    events = [malformed] if case != "independent" else [_sdk(12), malformed]
    target = "STREAM" if live else "REPLAY"
    other = "REPLAY" if live else "STREAM"
    monkeypatch.setenv(f"FAKE_CURSOR_SDK_{target}_USAGE_SEQUENCE_JSON", json.dumps(events))
    monkeypatch.setenv(f"FAKE_CURSOR_SDK_{other}_USAGE_SEQUENCE_JSON", "[]")
    if live:
        if case != "malformed_only":
            monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(20)))
        else:
            monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON", raising=False)
    else:
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON", raising=False)
        if lost:
            monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Sanitized stream"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)
    expected = None if case == "malformed_only" and live else 20
    coverage = "unknown" if expected is None else "partial"

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.inference_attempts == 1 and sends.read_text() == "1"
        assert cursor.known_total_tokens == expected
        assert cursor.coverage == coverage
        assert "invalid_cursor_usage_evidence" in report.diagnostics
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute(
                """SELECT publisher_attempt_id, source_digest, availability, import_origin,
                 json_extract(native_payload,'$.total_tokens')
                 FROM scheduler_usage_observations WHERE provider='cursor'"""
            ).fetchall()
            if expected is None:
                assert rows == []
                return None
            assert len(rows) == 1 and rows[0][-1] == expected
            fact = conn.execute(
                """SELECT publisher_attempt_id, coverage, settlement_status, import_origin
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
            ).fetchone()
            assert fact["coverage"] == coverage
            return fact, rows

    original = check(db)
    for path in tick.artifacts.run_root(run).rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl"}:
            assert "unknown" not in path.read_text(encoding="utf-8")
    _sdk_recovery_cycle(db, root, git_repo, original, check, sends, tmp_path)


def _ordered_usage(pairs):
    payload = {}
    for key, value in pairs:
        payload[key] = value
    return payload


@pytest.mark.parametrize("live,lost", [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("order", ["malformed_then_false", "false_then_malformed"])
def test_r28_provider_rejected_cannot_override(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, live, order
):
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    counters = [
        ("input_tokens", 27),
        ("output_tokens", 3),
        ("cache_read_tokens", 0),
        ("cache_write_tokens", 0),
        ("total_tokens", 30),
    ]
    malformed = (
        [*counters, ("reasoning_tokens", "unknown"), ("rejected", False)]
        if order == "malformed_then_false"
        else [("rejected", False), *counters, ("reasoning_tokens", "unknown")]
    )
    events = [_ordered_usage(malformed)]
    target = "STREAM" if live else "REPLAY"
    other = "REPLAY" if live else "STREAM"
    monkeypatch.setenv(f"FAKE_CURSOR_SDK_{target}_USAGE_SEQUENCE_JSON", json.dumps(events))
    monkeypatch.setenv(f"FAKE_CURSOR_SDK_{other}_USAGE_SEQUENCE_JSON", "[]")
    if live:
        monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(20)))
    else:
        monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
        monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
        monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON", raising=False)
        if lost:
            monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Provider rejected"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)

    def check(path):
        report = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        cursor = next(item for item in report.breakdowns if item.provider == "cursor")
        assert cursor.inference_attempts == 1 and sends.read_text() == "1"
        assert cursor.known_total_tokens == 20
        assert cursor.coverage == "partial"
        assert "invalid_cursor_usage_evidence" in report.diagnostics
        assert "conflicting_cursor_usage_evidence" not in report.diagnostics
        with SqliteSchedulerStore.open_readonly(path).begin_read() as conn:
            rows = conn.execute(
                """SELECT publisher_attempt_id, source_digest, availability, import_origin,
                 json_extract(native_payload,'$.total_tokens')
                 FROM scheduler_usage_observations WHERE provider='cursor'"""
            ).fetchall()
            assert len(rows) == 1 and rows[0][-1] == 20
            fact = conn.execute(
                """SELECT publisher_attempt_id, coverage, settlement_status, import_origin
                FROM scheduler_usage_attempt_facts WHERE provider='cursor'"""
            ).fetchone()
            assert fact["coverage"] == "partial"
            return fact, rows

    original = check(db)
    for path in tick.artifacts.run_root(run).rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl"}:
            text = path.read_text(encoding="utf-8")
            assert "unknown" not in text
    _sdk_recovery_cycle(db, root, git_repo, original, check, sends, tmp_path)


@pytest.mark.parametrize("case", ["omitted", "zero", "independent", "extension"])
def test_r28_valid_stream_controls(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case):
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_GET_USAGE_JSON", json.dumps(_sdk(20)))
    monkeypatch.delenv("FAKE_CURSOR_SDK_USAGE_JSON", raising=False)
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", "[]")
    if case == "omitted":
        events = [_sdk(12)]
        expected, coverage, invalid = 20, "complete", False
    elif case == "zero":
        events = [{**_sdk(12), "reasoning_tokens": 0}]
        expected, coverage, invalid = 20, "complete", False
    elif case == "extension":
        events = [{**_sdk(12), "note": "extension", "rejected": True}]
        expected, coverage, invalid = 20, "complete", False
    else:
        events = [
            _sdk(12),
            {
                **_sdk(30),
                "reasoning_tokens": "unknown",
                "rejected": False,
            },
        ]
        expected, coverage, invalid = 20, "partial", True
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", json.dumps(events))
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Valid stream controls"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)
    report = scheduler_usage(run, db_path=db, artifact_root=tmp_path / "absent").direct
    cursor = next(item for item in report.breakdowns if item.provider == "cursor")
    assert cursor.inference_attempts == 1 and sends.read_text() == "1"
    assert cursor.known_total_tokens == expected
    assert cursor.coverage == coverage
    assert ("invalid_cursor_usage_evidence" in report.diagnostics) == invalid
    for path in tick.artifacts.run_root(run).rglob("*"):
        if path.is_file() and path.suffix in {".json", ".jsonl"}:
            assert "unknown" not in path.read_text(encoding="utf-8")
    original = (cursor.known_total_tokens, cursor.coverage, report.diagnostics)

    def check(path):
        again = scheduler_usage(run, db_path=path, artifact_root=tmp_path / "absent").direct
        item = next(row for row in again.breakdowns if row.provider == "cursor")
        assert (item.known_total_tokens, item.coverage, again.diagnostics) == original
        return original

    _sdk_recovery_cycle(db, root, git_repo, original, check, sends, tmp_path)
