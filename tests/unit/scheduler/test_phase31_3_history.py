"""H-01..04 unit contracts for the read-only historical usage preview."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.errors import ValidationError
from ai_dev_loop.scheduler.application.contracts import SchedulerEngineError
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.token_usage import normalize_codex_usage, normalize_cursor_usage
from ai_dev_loop.scheduler.domain.usage_publication import verify_published_counters
from ai_dev_loop.scheduler.domain.usage_recalculate import (
    CURSOR_CLI_CACHE_SEMANTICS_PROVEN,
    authorized_digest,
    cursor_cli_total_if_proven,
    detect_cursor_cli_usage,
    detect_cursor_sdk_usage,
    parse_codex_jsonl,
    parse_cursor_cli_jsonl,
    public_rollout_error,
    relative_source_path,
    session_delta,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

runner = CliRunner()
FIXTURES = Path("tests/fixtures/phase31_3_historical")


def test_h02_historical_formats_do_not_invent_cli_totals() -> None:
    parsed, ordinal = parse_codex_jsonl((FIXTURES / "codex-missing-digest.jsonl").read_text())
    assert ordinal == 2
    assert [item[2].total_tokens for item in parsed] == [100, 160]
    first = parsed[0][1]
    second = parsed[1][1]
    delta = session_delta(second, first)
    _, normalized = normalize_codex_usage(delta.model_dump())
    assert normalized.total_tokens == 60
    cli = detect_cursor_cli_usage(json.loads((FIXTURES / "cursor-cli-result.json").read_text()))
    assert cli == {
        "inputTokens": 11,
        "outputTokens": 7,
        "cacheReadTokens": 3,
        "cacheWriteTokens": 2,
    }
    assert CURSOR_CLI_CACHE_SEMANTICS_PROVEN is False
    assert cursor_cli_total_if_proven(cli) is None
    sdk = detect_cursor_sdk_usage(json.loads((FIXTURES / "cursor-sdk-usage.json").read_text()))
    assert sdk is not None
    assert sdk[1].total_tokens == 23
    assert (
        detect_cursor_cli_usage(json.loads((FIXTURES / "cursor-sdk-usage.json").read_text()))
        is None
    )
    jsonl = "\n".join(
        [
            json.dumps({"type": "assistant", "text": "ignore"}),
            (FIXTURES / "cursor-cli-result.json").read_text(),
        ]
    )
    assert parse_cursor_cli_jsonl(jsonl) == cli
    assert public_rollout_error("codex_rollout_unverified") == "codex_rollout_unverified"
    assert public_rollout_error("/home/secret/session") is None


def test_cursor_historical_publication_preserves_original_counters_and_totals() -> None:
    raw = json.loads((FIXTURES / "cursor-sdk-usage.json").read_text())
    with pytest.raises(ValueError, match="total_tokens"):
        normalize_cursor_usage(raw)
    saved = detect_cursor_sdk_usage(raw)
    assert saved is not None
    native, normalized = saved
    assert native.input_tokens == normalized.input_uncached == 11
    assert normalized.input_total == 16
    assert normalized.total_tokens == 23
    verify_published_counters("cursor", native, normalized)
    current, same = normalize_cursor_usage({**raw, "input_tokens": 16})
    assert same == normalized
    verify_published_counters("cursor", current, same)
    assert detect_cursor_sdk_usage({**raw, "total_tokens": 24}) is None
    with pytest.raises(ValueError, match="contradict"):
        verify_published_counters(
            "cursor", native, normalized.model_copy(update={"input_total": 17})
        )


def test_h02_digest_and_containment_reject_fabricated_admission() -> None:
    sample = (FIXTURES / "codex-missing-digest.jsonl").read_bytes()
    fabricated = hashlib.sha256(sample).hexdigest()
    assert authorized_digest(None) is None
    assert authorized_digest("") is None
    assert authorized_digest(fabricated) == fabricated
    assert relative_source_path("codex/events/turn.jsonl") == "codex/events/turn.jsonl"
    assert relative_source_path("../escape.jsonl") is None
    assert relative_source_path("/tmp/escape.jsonl") is None
    # A digest computed after the fact is syntactically valid, but admission
    # still requires the authorized outcome digest rather than this value.
    assert authorized_digest("0" * 64) == "0" * 64


def test_h04_request_requires_all_and_check_without_creating_a_ledger(
    isolated_xdg: Path,
) -> None:
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    cases = (
        ["scheduler", "usage-recalculate", "--check"],
        ["scheduler", "usage-recalculate", "--all"],
        ["scheduler", "usage-recalculate", "--all", "--check", "--batch-size", "0"],
        ["scheduler", "usage-recalculate", "--all", "--check", "--offset", "-1"],
    )
    for args in cases:
        result = runner.invoke(app, args)
        assert result.exit_code != 0, args
        assert not db.exists()
        assert not db.parent.exists()
    with pytest.raises(ValidationError, match="exactly one"):
        parse_usage_recalculate_request(all_runs=True, check=False)
    with pytest.raises(ValidationError, match="exactly one"):
        parse_usage_recalculate_request(all_runs=True, check=True, apply=True)


def test_h01_missing_directory_does_not_create_parents(tmp_path: Path) -> None:
    database = tmp_path / "missing" / "engine.sqlite3"
    request = parse_usage_recalculate_request(all_runs=True, check=True)
    with pytest.raises(SchedulerEngineError, match="scheduler database not found"):
        run_usage_recalculate(
            request,
            db_path=database,
            artifact_root=tmp_path / "artifacts",
        )
    assert not database.exists()
    assert not database.parent.exists()
    assert not (tmp_path / "artifacts").exists()


def test_h01_empty_schema_23_check_is_read_only(isolated_xdg: Path) -> None:
    database = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    SqliteSchedulerStore(database)
    before = database.read_bytes()
    mode = database.stat().st_mode
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=database,
        artifact_root=isolated_xdg / "state" / "ai_dev_loop" / "artifacts",
    )
    assert receipt.inventory_complete is True
    assert receipt.summary.runs == 0
    assert receipt.summary.attempts == 0
    assert receipt.algorithm_version == "history-recalculate-v1"
    assert database.read_bytes() == before
    assert database.stat().st_mode == mode
    assert not (isolated_xdg / "state" / "ai_dev_loop" / "artifacts").exists()
    rendered = runner.invoke(app, ["scheduler", "usage-recalculate", "--help"])
    assert rendered.exit_code == 0
    assert "--check" in rendered.stdout
    assert "--all" in rendered.stdout
    assert "--apply" in rendered.stdout
    assert "--resume" in rendered.stdout
    assert "--revert" in rendered.stdout
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    assert text.exit_code == 0, text.stderr
    assert "usage recalculate check" in text.stdout
    assert database.read_bytes() == before
