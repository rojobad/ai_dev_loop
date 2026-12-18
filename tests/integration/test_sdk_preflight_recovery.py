"""Manual recovery of a correction that timed out before any SDK send."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from tests.integration.test_phase25_3_sdk_recovery import (
    _bind_fake_sdk_run,
    _submit_sdk_run,
    _tick_until_kind,
)
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.scheduler.application.cursor_recovery_evidence import (
    analyze_cursor_recovery_evidence,
)
from ai_dev_loop.scheduler.application.cursor_sdk_preflight_recovery import (
    PREFLIGHT_UNSENT_PROOF_REL,
)
from ai_dev_loop.scheduler.application.cursor_sdk_successor import (
    authenticate_sdk_successor_authority,
)
from ai_dev_loop.scheduler.domain.cursor_contract import cursor_sdk_attempt_journal_rel
from ai_dev_loop.scheduler.domain.events import AbortRequestedEvent
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.state import sha256_bytes, utc_now

REVIEWER = "019abc00-1111-4222-8333-666666666666"


@pytest.fixture
def failed_preflight(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    monkeypatch.setenv("FAKE_CODEX_BOOTSTRAP_SESSION_ID", REVIEWER)
    counter = tmp_path / "send-count"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(counter))
    run_id, db, artifacts_root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Preflight correction recovery"
    )
    waiting = _tick_until_kind(tick, store, run_id, "waiting_for_cursor_fix")
    monkeypatch.setenv("FAKE_CURSOR_SDK_TURN_PREFLIGHT_FAILURE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_PREFLIGHT_TIMEOUT", "1")
    blocked = _tick_until_kind(tick, store, run_id, "blocked")
    assert blocked.block_reason_kind == "cursor_sdk_preflight_failed"
    assert counter.read_text() == "1"
    return run_id, db, artifacts_root, store, tick, waiting, counter


def test_preflight_timeout_force_preserves_checkpoint_and_sends_correction_once(
    failed_preflight, monkeypatch
):
    run_id, _, artifacts_root, store, tick, waiting, counter = failed_preflight
    artifacts = ProtectedArtifactStore(artifacts_root)
    root = artifacts.run_root(run_id)
    runner = CliRunner()
    checked = runner.invoke(
        app, ["scheduler", "cursor-retry", run_id, "--check", "--output", "json"]
    )
    assert checked.exit_code == 0, (checked.output, checked.exception)
    assert json.loads(checked.stdout)["reason_code"] == "authenticated_cursor_sdk_preflight_unsent"
    assert not (root / PREFLIGHT_UNSENT_PROOF_REL).exists()
    with store.begin_read() as conn:
        original, _, _ = store.load_validated_snapshot(conn, run_id)
    result = runner.invoke(
        app, ["scheduler", "cursor-retry", run_id, "--force", "--output", "json"]
    )
    if result.exception:
        raise result.exception
    assert result.exit_code == 0, result.output
    successor = json.loads(result.stdout)["successor_run_id"]
    with store.begin_read() as conn:
        recovered, _, _ = store.load_validated_snapshot(conn, successor)
        source_after, _, _ = store.load_validated_snapshot(conn, run_id)
        assert source_after == original
        assert recovered.kind == "waiting_for_cursor_fix"
        assert recovered.context == waiting.context
        assert recovered.cursor.sdk == waiting.cursor.sdk
        assert recovered.cursor.staged_patch_sha256 == waiting.cursor.staged_patch_sha256
        assert recovered.codex == waiting.codex
        assert authenticate_sdk_successor_authority(store, artifacts, conn, successor)
    replay = runner.invoke(
        app, ["scheduler", "implementer-retry", run_id, "--force", "--output", "json"]
    )
    assert replay.exit_code == 0, (replay.output, replay.exception)
    assert json.loads(replay.stdout)["run_id"] == successor
    assert counter.read_text() == "1"
    monkeypatch.delenv("FAKE_CURSOR_SDK_TURN_PREFLIGHT_FAILURE")
    _bind_fake_sdk_run(monkeypatch, artifacts_root, successor)
    completed = _tick_until_kind(tick, store, successor, "completed")
    assert completed.cursor.iteration == 2
    assert completed.codex.reviewer_session_id == REVIEWER
    assert completed.cursor.sdk.conversation_owner_run_id == run_id
    assert counter.read_text() == "2"
    with store.begin_read() as conn:
        # Immutable authentication remains valid after the agents change the index.
        assert authenticate_sdk_successor_authority(store, artifacts, conn, successor)


@pytest.mark.parametrize(
    "damage,reason",
    [
        ("journal", "ineligible_preflight_dispatch_exists"),
        ("patch", "ineligible_preflight_staged_patch_mismatch"),
        ("artifact", "corrupt_preflight_checkpoint"),
        ("nonterminal", "ineligible_pending_termination"),
        ("not_timeout", "ineligible_preflight_not_timeout"),
        ("wrong_operation", "ineligible_preflight_not_timeout"),
        ("native_run", "ineligible_preflight_capture_not_empty"),
        ("events", "ineligible_preflight_capture_not_empty"),
        ("abort", "ineligible_pending_termination"),
        ("pending_effect", "ineligible_pending_termination"),
    ],
)
def test_preflight_recovery_rejects_incomplete_or_unsafe_evidence(
    failed_preflight, git_repo, damage, reason
):
    run_id, _, artifacts_root, store, _, waiting, _ = failed_preflight
    artifacts = ProtectedArtifactStore(artifacts_root)
    with store.begin_read() as conn:
        attempt = conn.execute(
            "SELECT * FROM scheduler_attempts WHERE run_id=? AND iteration=2", (run_id,)
        ).fetchone()
    root = artifacts.run_root(run_id)
    if damage == "journal":
        journal = root / cursor_sdk_attempt_journal_rel(attempt["attempt_id"])
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text("")
    elif damage == "patch":
        (git_repo / "tracked.txt").write_text("changed after review\n")
        subprocess.run(["git", "add", "tracked.txt"], cwd=git_repo, check=True)
    elif damage == "artifact":
        (root / waiting.codex.latest_fix_prompt_path).unlink()
    elif damage == "nonterminal":
        with store.begin_immediate() as conn:
            conn.execute(
                "UPDATE scheduler_attempts SET status='active' WHERE attempt_id=?",
                (attempt["attempt_id"],),
            )
    elif damage == "abort":
        with store.begin_immediate() as conn:
            store.append_event(
                conn,
                event_id="evt-test-abort",
                run_id=run_id,
                sequence=store.next_event_sequence(conn, run_id),
                event=AbortRequestedEvent(run_id=run_id, reason="test"),
                now=utc_now(),
            )
    elif damage == "pending_effect":
        with store.begin_immediate() as conn:
            conn.execute(
                "UPDATE scheduler_effects SET status='pending' WHERE dispatch_id=?",
                (attempt["dispatch_id"],),
            )
    else:
        # Re-sign a synthetic capture so rejection tests the semantic guard,
        # rather than stopping earlier on the intentionally changed checksum.
        stdout = root / attempt["stdout_artifact_path"]
        outcome = json.loads(stdout.read_text())
        if damage == "not_timeout":
            outcome["sdk_failure"]["code"] = "sdk_error"
        elif damage == "wrong_operation":
            outcome["sdk_failure"]["operation"] = "resume"
        else:
            metadata_file = root / outcome["metadata_path"]
            metadata = json.loads(metadata_file.read_text())
            if damage == "native_run":
                metadata["native_run_id"] = "run-019abc00-1111-4222-8333-555555555555"
            elif damage == "events":
                event_file = root / outcome["events_path"]
                event_file.write_bytes(b"{}\n")
                for item in (metadata, outcome):
                    item["events_stored_bytes"] = 3
                    item["events_sha256"] = sha256_bytes(event_file.read_bytes())
            metadata_file.write_text(json.dumps(metadata))
            outcome["metadata_sha256"] = sha256_bytes(metadata_file.read_bytes())
        stdout.write_text(json.dumps(outcome))
        envelope_file = root / attempt["result_artifact_path"]
        envelope = json.loads(envelope_file.read_text())
        envelope["stdout_sha256"] = sha256_bytes(stdout.read_bytes())
        envelope_file.write_text(json.dumps(envelope))
        with store.begin_immediate() as conn:
            conn.execute(
                "UPDATE scheduler_attempts SET completion_envelope_sha256=? WHERE attempt_id=?",
                (sha256_bytes(envelope_file.read_bytes()), attempt["attempt_id"]),
            )
    checked = analyze_cursor_recovery_evidence(store, artifacts, run_id)
    assert not checked.receipt.recovery_supported
    assert checked.receipt.reason_code == reason
    forced = CliRunner().invoke(
        app, ["scheduler", "cursor-retry", run_id, "--force", "--output", "json"]
    )
    assert forced.exit_code != 0
    with store.begin_read() as conn:
        assert not store.list_cursor_initial_recoveries_for_source(conn, source_run_id=run_id)


def test_incident_snapshot_cli_check_and_force(tmp_path, monkeypatch):
    """Opt-in acceptance against a private offline snapshot, never live state.

    The snapshot contains snapshot-info.json, baseline-engine.sqlite3, artifacts/
    and repository/.git. Each invocation makes its own disposable state copy.
    """
    import os
    import shutil

    from ai_dev_loop.runners.git import git_diff_cached_patch_bytes

    location = os.environ.get("AI_DEV_LOOP_PREFLIGHT_SNAPSHOT")
    if not location:
        pytest.skip("private incident snapshot not supplied")
    snapshot = Path(location)
    info = json.loads((snapshot / "snapshot-info.json").read_text())
    run_id = info["run_id"]
    assert snapshot.resolve() != (Path.home() / ".local/state/ai_dev_loop").resolve()
    shutil.copy2(snapshot / "baseline-engine.sqlite3", tmp_path / "engine.sqlite3")
    shutil.copytree(snapshot / "artifacts", tmp_path / "artifacts")
    patch_bytes = git_diff_cached_patch_bytes(snapshot / "repository")
    monkeypatch.setattr(
        "ai_dev_loop.scheduler.application.cursor_sdk_preflight_recovery.git_diff_cached_patch_bytes",
        lambda _: patch_bytes,
    )
    for module in ("cursor_recovery_check", "cursor_initial_recovery"):
        monkeypatch.setattr(
            f"ai_dev_loop.scheduler.application.{module}.default_engine_db_path",
            lambda: tmp_path / "engine.sqlite3",
        )
        monkeypatch.setattr(
            f"ai_dev_loop.scheduler.application.{module}.default_artifact_root",
            lambda: tmp_path / "artifacts",
        )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    artifacts = ProtectedArtifactStore(tmp_path / "artifacts")
    with store.begin_read() as conn:
        source, _, _ = store.load_validated_snapshot(conn, run_id)
    runner = CliRunner()
    checked = runner.invoke(
        app, ["scheduler", "cursor-retry", run_id, "--check", "--output", "json"]
    )
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.stdout)["reason_code"] == "authenticated_cursor_sdk_preflight_unsent"
    forced = runner.invoke(
        app, ["scheduler", "cursor-retry", run_id, "--force", "--output", "json"]
    )
    if forced.exception:
        raise forced.exception
    successor = json.loads(forced.stdout)["successor_run_id"]
    with store.begin_read() as conn:
        current, _, _ = store.load_validated_snapshot(conn, run_id)
        recovered, _, _ = store.load_validated_snapshot(conn, successor)
        sequence = store.load_validated_sequence_state(conn, source.context.sequence.sequence_id)
        assert current == source
        assert sequence.current_run_id == successor
        assert sequence.current_ordinal == source.context.sequence.ordinal == 10
        assert type(sequence).__name__ == "ActiveSequenceState"
        assert recovered.kind == "waiting_for_cursor_fix"
        assert recovered.cursor.iteration == 2
        assert recovered.codex.reviews_completed == 1
        assert recovered.context == source.context
        assert authenticate_sdk_successor_authority(store, artifacts, conn, successor)
        assert (
            artifacts.read_verified_bytes(
                successor,
                recovered.cursor.staged_patch_path,
                expected_sha256=recovered.cursor.staged_patch_sha256,
            )
            == patch_bytes
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM scheduler_effects WHERE run_id=? AND effect_kind='cursor.run_turn' AND status='pending'",
                (successor,),
            ).fetchone()[0]
            == 1
        )
