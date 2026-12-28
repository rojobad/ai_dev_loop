"""R-01..05 unit contracts for Codex usage recovery."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from itertools import permutations
from pathlib import Path

import pytest
from tests.unit.scheduler.test_phase31_2_evidence import SID, local, task, usage, write
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.errors import ValidationError
from ai_dev_loop.scheduler.application import codex_rollout
from ai_dev_loop.scheduler.application.codex_rollout_recovery import (
    RecoveryAttempt,
    recover_codex_attempts,
)
from ai_dev_loop.scheduler.application.usage_recalculate import parse_usage_recalculate_request
from ai_dev_loop.scheduler.domain.codex_usage import (
    RolloutInterval,
    RolloutPrefix,
    reconcile_complete_turn_amount,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage
from ai_dev_loop.scheduler.domain.usage_recalculate import inspect_codex_jsonl

runner = CliRunner()
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
OTHER = "019def00-0000-0000-0000-0000000000bb"


def _native(total: int, *, cached: int | None = None) -> ProviderNativeUsage:
    payload: dict[str, int] = {"input_tokens": total, "output_tokens": 0, "total_tokens": total}
    if cached is not None:
        payload["cached_input_tokens"] = cached
    return ProviderNativeUsage.model_validate(payload)


def _attempt(**overrides: object) -> RecoveryAttempt:
    values: dict[str, object] = {
        "attempt_id": "a1",
        "session_id": SID,
        "session": session_key(SID),
        "role": "implementer",
        "model": "gpt-5.5",
        "bootstrap": True,
        "previous_attempt_id": None,
        "causal_order": 1,
        "endpoint": None,
        "closed": False,
        "stdout_turn": None,
        "launch_at": (NOW - timedelta(seconds=5)).isoformat(),
        "completed_at": (NOW + timedelta(seconds=10)).isoformat(),
        "already_proven": False,
        "evidence_ok": True,
        "identity_ok": True,
        "stdout_ambiguous": False,
        "launch_prefix": None,
    }
    values.update(overrides)
    return RecoveryAttempt(**values)  # type: ignore[arg-type]


def test_r01_anchor_keeps_window_when_prefix_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local(tmp_path, monkeypatch)
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    monkeypatch.setattr(codex_rollout, "_SECONDS", 0)
    codex_rollout.anchor(invocation)
    assert "usage_window_start" in invocation
    assert invocation["usage_prefix_error"] == "codex_rollout_budget"
    captured = codex_rollout.capture(invocation, SID, stop=NOW + timedelta(seconds=1))
    assert captured == {"usage_rollout_error": "codex_rollout_budget"}
    public = {
        key: value
        for key, value in invocation.items()
        if key not in {"session_id", "reviewer_session_id"}
    }
    assert SID not in json.dumps(public)
    assert SID not in json.dumps(captured)


def test_r01_private_root_and_beelink_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    assert "usage_prefix" in invocation
    assert "usage_prefix_error" not in invocation

    home = Path(os.environ["CODEX_HOME"])
    home.chmod(0o775)
    (home / "sessions").chmod(0o775)
    path.chmod(0o664)
    blocked = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(blocked)
    assert "usage_window_start" in blocked
    assert blocked["usage_prefix_error"] == "codex_rollout_unsafe"
    assert "usage_prefix" not in blocked
    assert oct(home.stat().st_mode & 0o777) == "0o775"
    assert oct(path.stat().st_mode & 0o777) == "0o664"


@pytest.mark.parametrize("role_key", ["session_id", "reviewer_session_id"])
@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("missing", "codex_rollout_missing"),
        ("corrupt", "codex_rollout_corrupt"),
        ("partial", "codex_rollout_corrupt"),
        ("unsafe", "codex_rollout_unsafe"),
        ("budget", "codex_rollout_budget"),
    ],
)
def test_r01_bootstrap_and_resume_keep_exact_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role_key: str,
    setup: str,
    expected: str,
) -> None:
    path = local(tmp_path, monkeypatch)
    if setup != "missing":
        write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    if setup == "corrupt":
        path.write_bytes(path.read_bytes() + b'{"type":\n')
        path.chmod(0o600)
    if setup == "partial":
        path.write_bytes(path.read_bytes() + b'{"type":')
        path.chmod(0o600)
    invocation = {role_key: SID, "model": "gpt-5.5", "review_model": "gpt-5.5"}
    if setup == "unsafe":
        Path(os.environ["CODEX_HOME"]).chmod(0o775)
        path.chmod(0o664)
    if setup == "budget":
        monkeypatch.setattr(codex_rollout, "_SECONDS", 0)
    if setup != "missing" or role_key == "session_id":
        codex_rollout.anchor(invocation)
    else:
        invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
        codex_rollout.anchor(invocation)
    if "usage_window_start" not in invocation:
        invocation["usage_window_start"] = NOW.isoformat()
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="b", has_stdout=True
    )
    assert result.get("usage_rollout_error") == expected
    assert "usage_rollout" not in result
    frozen = (
        codex_rollout.freeze_authenticated_rollout(SID)
        if setup != "missing"
        else codex_rollout.freeze_authenticated_rollout(SID)
    )
    if setup == "missing":
        assert frozen.diagnostic == "codex_rollout_missing"
    elif setup == "unsafe":
        assert frozen.diagnostic == "codex_rollout_unsafe"
    elif setup == "budget":
        assert frozen.diagnostic == "codex_rollout_budget"
    else:
        assert frozen.diagnostic == "codex_rollout_corrupt"
    assert SID not in json.dumps({"diagnostic": frozen.diagnostic, "result": result})


def test_r01_missing_corrupt_and_stdout_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    missing = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(missing)
    assert missing["usage_prefix_error"] == "codex_rollout_missing"
    write(path, task("a", 100))
    path.write_bytes(path.read_bytes() + b'{"type":\n')
    path.chmod(0o600)
    corrupt = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(corrupt)
    assert "usage_window_start" in corrupt
    assert corrupt.get("usage_prefix_error") == "codex_rollout_corrupt"
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_corrupt"
    assert SID not in json.dumps({"diagnostic": frozen.diagnostic})


@pytest.mark.parametrize("role_key", ["session_id", "reviewer_session_id"])
def test_r01_both_roles_resume_keep_stdout_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role_key: str
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {role_key: SID, "model": "gpt-5.5", "review_model": "gpt-5.5"}
    home = Path(os.environ["CODEX_HOME"])
    home.chmod(0o775)
    path.chmod(0o664)
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, task("b", 140, at=NOW, last=40))
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="b", has_stdout=True
    )
    assert result.get("usage_rollout_error") == "codex_rollout_unsafe"
    assert "usage_rollout" not in result


def test_r02_recovers_unambiguous_historical_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 140, at=NOW, last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            attempt_id="a1",
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    cache = recover_codex_attempts(attempts)
    assert cache.opens == 1
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)
    dumped = json.dumps([item.diagnostic for item in attempts])
    assert SID not in dumped
    assert "PRIVATE-DECOY" not in dumped


def test_r02_marker_free_silent_failure_uses_causal_frontiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 140, at=NOW, last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            attempt_id="a1",
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(140)


def test_r02_rejects_unauthenticated_and_decoy_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100))
    decoy = path.with_name(f"rollout-2026-12-23T12-00-00-{OTHER}.jsonl")
    write(decoy, task("z", 999, at=NOW), sid=OTHER)
    opened: list[str] = []
    original = codex_rollout.freeze_authenticated_rollout

    def spy(sid: str, *, not_after: datetime | None = None):
        opened.append(sid)
        return original(sid, not_after=not_after)

    monkeypatch.setattr(
        "ai_dev_loop.scheduler.application.codex_rollout_recovery.freeze_authenticated_rollout",
        spy,
    )
    contradictory = [
        _attempt(session_id=OTHER, session=session_key(SID), evidence_ok=True),
    ]
    recover_codex_attempts(contradictory)
    assert opened == []
    assert contradictory[0].recovered is False

    missing_evidence = [_attempt(evidence_ok=False, stdout_turn="a")]
    recover_codex_attempts(missing_evidence)
    assert opened == []
    assert missing_evidence[0].recovered is False

    identity = [_attempt(identity_ok=False, stdout_turn="a")]
    recover_codex_attempts(identity)
    assert opened == []

    valid = [_attempt(stdout_turn="a", endpoint=_native(100), closed=True, already_proven=True)]
    recover_codex_attempts(valid)
    assert opened == [SID]
    assert OTHER not in opened
    assert decoy.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "overrides",
    [
        {"model": None},
        {"model": "other"},
        {"launch_at": (NOW + timedelta(seconds=20)).isoformat()},
        {"stdout_turn": "missing"},
        {"completed_at": None},
    ],
)
def test_r02_rejects_missing_or_contradictory_association(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object]
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 140, at=NOW, last=40))
    attempt = _attempt(
        bootstrap=False,
        previous_attempt_id="a0",
        causal_order=2,
        stdout_turn="b",
        launch_at=(NOW - timedelta(seconds=1)).isoformat(),
        completed_at=(NOW + timedelta(seconds=1)).isoformat(),
    )
    for key, value in overrides.items():
        setattr(attempt, key, value)
    recover_codex_attempts(
        [
            _attempt(
                attempt_id="a0",
                causal_order=1,
                endpoint=_native(100),
                closed=True,
                stdout_turn="a",
                already_proven=True,
                launch_at=(NOW - timedelta(seconds=4)).isoformat(),
                completed_at=(NOW - timedelta(seconds=2)).isoformat(),
            ),
            attempt,
        ]
    )
    assert attempt.recovered is False
    if (
        "model" in overrides
        or "launch_at" in overrides
        or overrides.get("stdout_turn") == "missing"
        or "completed_at" in overrides
    ):
        assert attempt.diagnostic == "codex_rollout_unverified"


def test_r02_rejects_foreign_ambiguous_and_unsafe_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("foreign", 130, at=NOW, model="other"))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3)))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is False

    path.unlink()
    path.symlink_to(tmp_path / "missing.jsonl")
    linked = [_attempt()]
    recover_codex_attempts(linked)
    assert linked[0].diagnostic in {
        "codex_rollout_unsafe",
        "codex_rollout_missing",
        "codex_rollout_corrupt",
        "codex_rollout_unverified",
    }


def test_r03_gap_does_not_load_onto_later_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("gap", 140, at=NOW, model="other"))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3)))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(210)
    assert attempts[1].diagnostic in {None, "codex_rollout_attribution_gap"}
    if attempts[1].rollout is not None:
        assert attempts[1].rollout.closed_after_gap is True
        assert attempts[1].rollout.complete is False
        recovered = attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens
        assert recovered == 70


def test_r03_foreign_conflict_close_and_unclosed_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("foreign", 180, at=NOW, model="other"))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=30))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)
    assert attempts[2].diagnostic is None
    if attempts[2].rollout is not None:
        recovered = attempts[2].rollout.end.total_tokens - attempts[2].rollout.base.total_tokens
        assert recovered == 30

    path.unlink()
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("c", 220, at=NOW + timedelta(seconds=3)))
    conflict = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(conflict)
    assert conflict[1].diagnostic == "codex_rollout_conflict"

    path.unlink()
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 150, at=NOW, last=50, closed=False))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": NOW.isoformat(),
                "payload": {"type": "turn_aborted", "turn_id": "b"},
            }
        ],
    )
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=60))
    unclosed = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            closed=False,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(unclosed)
    assert unclosed[1].endpoint == _native(150)
    assert unclosed[2].endpoint == _native(210)
    assert unclosed[2].rollout is not None
    assert unclosed[2].rollout.base.total_tokens == 150


def test_r03_last_usage_quota_repeat_and_explicit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3), last=100))
    write(path, task("b", 140, at=NOW, last=100))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"

    path.unlink()
    write(path, task("a", 100, at=NOW - timedelta(seconds=3), last=100))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": NOW.isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": usage(100),
                        "last_token_usage": usage(100),
                    },
                },
            }
        ],
    )
    write(path, task("b", 100, at=NOW + timedelta(seconds=1), last=0))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic is None
    assert frozen.tasks[-1].end is not None
    assert frozen.tasks[-1].end.total_tokens == 100


def test_r03_bootstrap_zero_baseline_accepts_codex_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 0, at=NOW, last=0))
    zero = [
        _attempt(
            stdout_turn="a",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(zero)
    assert zero[0].recovered is True
    assert zero[0].endpoint == _native(0)
    assert zero[0].rollout is not None
    assert zero[0].rollout.base.cache_read_tokens is None
    assert zero[0].rollout.base.cached_input_tokens == 0

    path.unlink()
    write(path, task("a", 33, at=NOW, last=33))
    positive = [
        _attempt(
            role="reviewer",
            stdout_turn="a",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(positive)
    assert positive[0].recovered is True
    assert positive[0].endpoint == _native(33)


def test_r03_optional_cache_counters_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 140, at=NOW, last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100, cached=20),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210, cached=55),
            closed=True,
            stdout_turn="c",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint is not None
    assert attempts[0].endpoint.cached_input_tokens == 20
    assert attempts[2].endpoint is not None
    assert attempts[2].endpoint.cached_input_tokens == 55


def test_r04_append_preserves_historical_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 140, at=NOW, last=40))
    cut = NOW + timedelta(seconds=1)
    frozen = codex_rollout.freeze_authenticated_rollout(SID, not_after=cut)
    assert frozen.prefix is not None
    write(path, task("later", 300, at=NOW + timedelta(days=1), last=160))
    again = codex_rollout.freeze_authenticated_rollout(SID, not_after=cut)
    assert again.prefix == frozen.prefix
    assert [task.turn_key for task in again.tasks] == [task.turn_key for task in frozen.tasks]
    assert codex_rollout.revalidate_authenticated_rollout(SID, frozen.prefix) is None
    path.write_bytes(path.read_bytes()[: frozen.prefix.size - 2] + b" \n")
    path.chmod(0o600)
    assert (
        codex_rollout.revalidate_authenticated_rollout(SID, frozen.prefix)
        == "codex_rollout_corrupt"
    )


def test_r04_r05_cli_flag_and_help() -> None:
    help_text = runner.invoke(app, ["scheduler", "usage-recalculate", "--help"])
    assert help_text.exit_code == 0
    assert "--include-codex-rollouts" in help_text.stdout
    parsed = parse_usage_recalculate_request(all_runs=True, check=True, include_codex_rollouts=True)
    assert parsed.include_codex_rollouts is True
    with pytest.raises(ValidationError, match="resume cannot change"):
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id="a" * 32,
            include_codex_rollouts=True,
        )
    with pytest.raises(ValidationError, match="include-codex-rollouts"):
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert="historical",
            expected_digest="a" * 64,
            include_codex_rollouts=True,
        )
    assert usage(0)["total_tokens"] == 0


def test_f02_contradictory_stdout_turns_stay_disqualifying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("rollout-c", 140, at=NOW, last=40))
    inspected = inspect_codex_jsonl(
        "\n".join(
            [
                json.dumps({"type": "turn.started", "turn_id": "stdout-a"}),
                json.dumps({"type": "turn.started", "turn_id": "stdout-b"}),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "turn_id": "stdout-b",
                        "usage": usage(140),
                    }
                ),
            ]
        )
    )
    assert inspected.turn_conflict is True
    assert inspected.turn_id is None
    start_terminal = inspect_codex_jsonl(
        "\n".join(
            [
                json.dumps({"type": "turn.started", "turn_id": "stdout-a"}),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "turn_id": "stdout-b",
                        "usage": usage(140),
                    }
                ),
            ]
        )
    )
    assert start_terminal.turn_conflict is True
    attempts = [
        _attempt(
            stdout_ambiguous=inspected.turn_conflict,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].recovered is False
    assert attempts[0].diagnostic == "codex_rollout_ambiguous"
    assert attempts[0].endpoint is None
    start_terminal_attempts = [
        _attempt(
            stdout_ambiguous=start_terminal.turn_conflict,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(start_terminal_attempts)
    assert start_terminal_attempts[0].recovered is False
    assert start_terminal_attempts[0].diagnostic == "codex_rollout_ambiguous"


def test_f03_missing_local_counters_do_not_absorb_foreign_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("foreign", 180, at=NOW, last=40, model="other"))
    write(path, task("c", None, at=NOW + timedelta(seconds=3)))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)
    assert attempts[2].diagnostic == "codex_rollout_attribution_gap"
    if attempts[2].rollout is not None:
        recovered = attempts[2].rollout.end.total_tokens - attempts[2].rollout.base.total_tokens
        assert recovered != 70


def test_f13_marker_free_unique_windows_recover_without_stdout_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint == _native(100)
    assert attempts[0].diagnostic is None
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(140)
    assert attempts[1].diagnostic is None
    assert attempts[2].endpoint == _native(210)
    assert attempts[2].diagnostic is None


def test_f14_historical_cut_respects_record_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    extra = []
    for index in range(12):
        extra.append(
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=index)).isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(100)}},
            }
        )
    write(path, extra)
    path.write_bytes(path.read_bytes() + b"{not-json\n" * 8)
    path.chmod(0o600)
    loads = {"count": 0}
    original = json.loads

    def counted(raw, *args, **kwargs):
        loads["count"] += 1
        return original(raw, *args, **kwargs)

    monkeypatch.setattr(codex_rollout, "_MAX_RECORDS", 5)
    monkeypatch.setattr(codex_rollout.json, "loads", counted)
    frozen = codex_rollout.freeze_authenticated_rollout(SID, not_after=NOW + timedelta(days=1))
    assert frozen.diagnostic == "codex_rollout_budget"
    assert loads["count"] <= 8
    monkeypatch.setattr(codex_rollout, "_MAX_RECORDS", 100_000)
    write(path, task("later", 300, at=NOW + timedelta(days=2), last=200))
    cut = NOW + timedelta(seconds=1)
    first = codex_rollout.freeze_authenticated_rollout(SID, not_after=cut)
    again = codex_rollout.freeze_authenticated_rollout(SID, not_after=cut)
    assert first.prefix == again.prefix


def test_f16_late_counter_outside_attempt_window_is_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {"type": "task_started", "turn_id": "b"},
            },
            {
                "type": "turn_context",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {"model": "gpt-5.5", "turn_id": "b"},
            },
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=13)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": usage(140), "last_token_usage": usage(40)},
                },
            },
        ],
    )
    write(path, task("c", 210, at=NOW + timedelta(seconds=16), last=70))
    late = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            closed=False,
            launch_at=NOW.isoformat(),
            completed_at=(NOW + timedelta(seconds=9)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=10)).isoformat(),
            completed_at=(NOW + timedelta(seconds=18)).isoformat(),
        ),
    ]
    recover_codex_attempts(late)
    assert late[1].recovered is False
    assert late[1].endpoint != _native(140)

    path.unlink()
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {"type": "task_started", "turn_id": "b"},
            },
            {
                "type": "turn_context",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {"model": "gpt-5.5", "turn_id": "b"},
            },
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=8)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": usage(140), "last_token_usage": usage(40)},
                },
            },
        ],
    )
    in_window = [
        late[0],
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            closed=False,
            launch_at=NOW.isoformat(),
            completed_at=(NOW + timedelta(seconds=9)).isoformat(),
        ),
    ]
    recover_codex_attempts(in_window)
    assert in_window[1].recovered is True
    assert in_window[1].endpoint == _native(140)


def test_f17_rewritten_launch_prefix_cannot_authorize_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    prefix_bytes = path.read_bytes()
    launch = RolloutPrefix(size=len(prefix_bytes), sha256=hashlib.sha256(prefix_bytes).hexdigest())
    write(path, task("b", 140, at=NOW, last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    compatible = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(compatible)
    assert compatible[1].recovered is True
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"total_tokens": 100', b'"total_tokens": 101', 1))
    path.chmod(0o600)
    rewritten = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(rewritten)
    assert rewritten[0].endpoint == _native(100)
    assert rewritten[1].recovered is False
    assert rewritten[2].recovered is False
    path.write_bytes(original.replace(b'"total_tokens": 140', b'"total_tokens": 180', 1))
    path.chmod(0o600)
    inserted = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(inserted)
    assert inserted[1].recovered is False
    assert inserted[2].endpoint == _native(210)
    if inserted[2].rollout is not None:
        recovered = inserted[2].rollout.end.total_tokens - inserted[2].rollout.base.total_tokens
        assert recovered not in {70, 30}
    path.write_bytes(original[: launch.size - 2] + b" \n")
    path.chmod(0o600)
    truncated = [
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id=None,
            causal_order=1,
            stdout_turn="b",
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(truncated)
    assert truncated[0].recovered is False
    path.write_bytes(original)
    path.chmod(0o600)
    write(path, task("later", 300, at=NOW + timedelta(days=1), last=90))
    appended = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_prefix=launch,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(appended)
    assert appended[1].recovered is True
    assert appended[1].endpoint == _native(140)
    del invocation


def test_f11_bootstrap_capture_without_bound_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    path.write_bytes(path.read_bytes() + b'{"type":')
    path.chmod(0o600)
    invocation = {
        "model": "gpt-5.5",
        "usage_window_start": (NOW - timedelta(seconds=4)).isoformat(),
    }
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="a", has_stdout=False
    )
    assert result.get("usage_rollout_error") == "codex_rollout_corrupt"
    stdout = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="a", has_stdout=True
    )
    assert stdout.get("usage_rollout_error") in {
        "codex_rollout_corrupt",
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_prefix_error" not in invocation
    assert SID not in json.dumps(result)


def test_f11_resume_capture_keeps_corrupt_with_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    prefix_bytes = path.read_bytes()
    invocation["usage_prefix"] = {
        "size": len(prefix_bytes),
        "sha256": hashlib.sha256(prefix_bytes).hexdigest(),
    }
    write(path, task("b", None, at=NOW))
    path.write_bytes(path.read_bytes() + b'{"type":')
    path.chmod(0o600)
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="b", has_stdout=True
    )
    assert result.get("usage_rollout_error") == "codex_rollout_corrupt"
    assert result.get("usage_rollout_base", {}).get("total_tokens") == 100


def test_f21_proven_bootstrap_survives_closed_task_without_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", None, at=NOW))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint == _native(100)
    assert attempts[0].diagnostic is None


def test_f22_global_gap_recovers_only_last_local_increment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW - timedelta(seconds=4)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": usage(130)},
                },
            }
        ],
    )
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=4))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].rollout is not None
    recovered = attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens
    assert recovered == 4
    assert attempts[2].endpoint == _native(210)


def test_f19_turn_scope_does_not_merge_session_cumulatives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    write(path, task("b", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(70),
            closed=True,
            stdout_turn="b",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint == _native(100)
    assert attempts[1].endpoint == _native(70)
    assert attempts[1].diagnostic != "codex_rollout_conflict"


def test_f17_inspect_maps_only_failed_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    first = path.read_bytes()
    first_prefix = RolloutPrefix(size=len(first), sha256=hashlib.sha256(first).hexdigest())
    write(path, task("b", 140, at=NOW, last=40))
    second = path.read_bytes()
    second_prefix = RolloutPrefix(size=len(second), sha256=hashlib.sha256(second).hexdigest())
    path.write_bytes(second.replace(b'"total_tokens": 140', b'"total_tokens": 141', 1))
    path.chmod(0o600)
    failed, conflict = codex_rollout.inspect_authenticated_prefixes(
        SID, (first_prefix, second_prefix)
    )
    assert conflict is None
    assert first_prefix not in failed
    assert second_prefix in failed


def test_f19_turn_stdout_conflicts_with_rollout_difference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 145, at=NOW - timedelta(seconds=3), last=45))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=65))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(70),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint == _native(100)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(45)
    assert attempts[2].diagnostic == "codex_rollout_conflict"
    assert attempts[2].endpoint is None


def test_f22_counterless_stdout_keeps_global_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": NOW.isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(180)}},
            }
        ],
    )
    write(path, task("c", None, at=NOW + timedelta(seconds=3)))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[2].diagnostic in {
        "codex_rollout_global_gap",
        "codex_rollout_attribution_gap",
    }


def test_f22_closed_failure_without_last_keeps_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW - timedelta(seconds=4)).isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(130)}},
            }
        ],
    )
    write(path, task("b", 140, at=NOW - timedelta(seconds=3)))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140)
    assert attempts[1].closed is True
    assert attempts[1].diagnostic == "codex_rollout_global_gap"
    assert attempts[2].endpoint == _native(210)


def test_f22_two_local_increments_after_global_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW - timedelta(seconds=4)).isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(130)}},
            }
        ],
    )
    records = task("b", 140, at=NOW - timedelta(seconds=3), last=4)
    extra = {
        "type": "event_msg",
        "timestamp": (NOW - timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(150), "last_token_usage": usage(10)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].rollout is not None
    recovered = attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens
    assert recovered == 14


def test_f03_local_increment_survives_foreign_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8)))
    write(path, task("foreign", 130, at=NOW - timedelta(seconds=5), last=30, model="other"))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=10))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140)
    assert attempts[1].rollout is not None
    assert attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens == 10
    assert attempts[2].endpoint == _native(210)


def test_f03_successor_local_span_excludes_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 140, at=NOW - timedelta(seconds=6)))
    write(path, task("foreign", 180, at=NOW - timedelta(seconds=3), last=40, model="other"))
    records = task("c", 190, at=NOW + timedelta(seconds=3), last=10)
    extra = {
        "type": "event_msg",
        "timestamp": (NOW + timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(210), "last_token_usage": usage(20)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    attempts = [
        _attempt(
            endpoint=_native(140),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].rollout is not None
    recovered = attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens
    assert recovered == 20


def test_f21_foreign_before_bootstrap_blocks_counterless_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("foreign", 60, at=NOW - timedelta(seconds=3), last=60, model="other"))
    write(path, task("a", None, at=NOW))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].diagnostic == "codex_rollout_attribution_gap"


def test_f21_trailing_activity_blocks_counterless_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", None, at=NOW))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(80)}},
            }
        ],
    )
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=2)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].diagnostic in {
        "codex_rollout_attribution_gap",
        "codex_rollout_global_gap",
    }


def test_f23_rejected_discontinuity_is_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW, last=100))
    attempts = [
        _attempt(
            diagnostic="codex_counter_discontinuity",
            stdout_turn="a",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].recovered is False
    assert attempts[0].endpoint is None
    assert attempts[0].diagnostic == "codex_counter_discontinuity"


def test_f23_scope_unverified_is_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW, last=100))
    attempts = [
        _attempt(
            diagnostic="codex_scope_unverified",
            scope="unverified",
            stdout_turn="a",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].recovered is False
    assert attempts[0].diagnostic == "codex_scope_unverified"


def test_f24_duplicate_turn_blocks_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("b", 170, at=NOW, last=30))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=40))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert session_key("b") in frozen.ambiguous_turns
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is False
    assert attempts[1].diagnostic == "codex_rollout_ambiguous"
    assert attempts[1].endpoint != _native(140)
    assert attempts[0].endpoint == _native(100)


def test_f03_counted_endpoint_is_not_local_increment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8)))
    write(path, task("foreign", None, at=NOW - timedelta(seconds=5), model="other"))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3)))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is False
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)


def test_f19_turn_amount_keeps_whole_task_increment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    records = task("b", 120, at=NOW - timedelta(seconds=3), last=20)
    extra = {
        "type": "event_msg",
        "timestamp": (NOW - timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(140), "last_token_usage": usage(20)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(40)


def test_f22_first_local_baseline_is_not_latest_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW - timedelta(seconds=4)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": usage(130)},
                },
            }
        ],
    )
    records = task("b", 140, at=NOW - timedelta(seconds=3))
    extra = {
        "type": "event_msg",
        "timestamp": (NOW - timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(150), "last_token_usage": usage(10)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=60))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].rollout is not None
    recovered = attempts[1].rollout.end.total_tokens - attempts[1].rollout.base.total_tokens
    assert recovered == 10


def test_f21_outside_task_last_usage_marks_trailing_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", None, at=NOW))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": (NOW + timedelta(seconds=1)).isoformat(),
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": usage(60), "last_token_usage": usage(60)},
                },
            }
        ],
    )
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=2)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].diagnostic in {
        "codex_rollout_attribution_gap",
        "codex_rollout_global_gap",
    }


def test_f23_invalid_counters_are_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW, last=100))
    attempts = [
        _attempt(
            diagnostic="codex_invalid_counters",
            stdout_turn="a",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].recovered is False
    assert attempts[0].endpoint is None
    assert attempts[0].diagnostic == "codex_invalid_counters"


def test_f24_duplicate_turn_keeps_later_independent_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("b", 170, at=NOW, last=30))
    records = task("c", 190, at=NOW + timedelta(seconds=3), last=20)
    extra = {
        "type": "event_msg",
        "timestamp": (NOW + timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(210), "last_token_usage": usage(20)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert session_key("b") in frozen.ambiguous_turns
    assert any(task.turn_key == session_key("c") for task in frozen.tasks)
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is False
    assert attempts[2].recovered is True
    assert attempts[2].rollout is not None
    recovered = attempts[2].rollout.end.total_tokens - attempts[2].rollout.base.total_tokens
    assert recovered == 20


def test_f17_launch_prefix_conflict_is_per_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    first_launch = path.read_bytes()
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    second_launch = path.read_bytes()
    write(path, task("c", 180, at=NOW, last=40))
    third_launch = path.read_bytes()
    write(path, task("d", 210, at=NOW + timedelta(seconds=3), last=30))
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"total_tokens": 180', b'"total_tokens": 185', 1))
    path.chmod(0o600)
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_prefix=RolloutPrefix(
                size=len(first_launch), sha256=hashlib.sha256(first_launch).hexdigest()
            ),
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_prefix=RolloutPrefix(
                size=len(second_launch), sha256=hashlib.sha256(second_launch).hexdigest()
            ),
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            launch_prefix=RolloutPrefix(
                size=len(third_launch), sha256=hashlib.sha256(third_launch).hexdigest()
            ),
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140) or attempts[1].recovered is True
    assert attempts[2].recovered is False
    assert attempts[2].diagnostic in {"codex_rollout_corrupt", "codex_rollout_conflict"}


def test_f03_unmeasured_foreign_before_counted_bootstrap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("foreign", None, at=NOW - timedelta(seconds=3), model="other"))
    write(path, task("a", 100, at=NOW))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].diagnostic == "codex_rollout_attribution_gap"
    assert attempts[0].endpoint == _native(100)


def test_f03_counterless_foreign_keeps_local_twenty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("foreign", None, at=NOW - timedelta(seconds=5), model="other"))
    records = task("b", 120, at=NOW - timedelta(seconds=3))
    extra = {
        "type": "event_msg",
        "timestamp": (NOW - timedelta(seconds=3)).isoformat(),
        "payload": {"type": "token_count", "info": {"total_token_usage": usage(140)}},
    }
    write(path, [*records[:-1], extra, records[-1]])
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(70),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(20)
    assert attempts[2].endpoint == _native(70)


def test_f19_mixed_last_usage_keeps_predecessor_forty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    records = task("b", 120, at=NOW - timedelta(seconds=3))
    extra = {
        "type": "event_msg",
        "timestamp": (NOW - timedelta(seconds=3)).isoformat(),
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": usage(140), "last_token_usage": usage(20)},
        },
    }
    write(path, [*records[:-1], extra, records[-1]])
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(40)


def test_f22_trailing_global_keeps_closed_failure_forty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3)))
    write(
        path,
        [
            {
                "type": "event_msg",
                "timestamp": NOW.isoformat(),
                "payload": {"type": "token_count", "info": {"total_token_usage": usage(180)}},
            }
        ],
    )
    write(path, task("c", 210, at=NOW + timedelta(seconds=3)))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].diagnostic == "codex_rollout_global_gap"


def test_f21_counterless_bootstrap_stdout_is_next_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", None, at=NOW - timedelta(seconds=6)))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=40))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[0].endpoint == _native(100)
    assert attempts[0].diagnostic is None
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)


def test_f24_duplicate_foreign_ids_invalidate_stale_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8)))
    write(path, task("foreign", 130, at=NOW - timedelta(seconds=5), last=30, model="other"))
    write(path, task("foreign", 135, at=NOW - timedelta(seconds=4), last=5, model="other"))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3)))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert session_key("foreign") in frozen.ambiguous_turns
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is False
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)


def _cache_usage(total: int, cached: int) -> dict[str, int]:
    return {
        "input_tokens": total,
        "output_tokens": 0,
        "total_tokens": total,
        "cached_input_tokens": cached,
    }


def test_f07_turn_cache_conflict_and_compatible_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    records = task("a", 100, at=NOW, last=100)
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            info["total_token_usage"] = _cache_usage(100, 10)
            if isinstance(info.get("last_token_usage"), dict):
                info["last_token_usage"] = _cache_usage(100, 10)
    write(path, records)
    conflict = [
        _attempt(
            endpoint=ProviderNativeUsage.model_validate(_cache_usage(100, 20)),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(conflict)
    assert conflict[0].diagnostic == "codex_rollout_conflict"
    omitted = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    ]
    recover_codex_attempts(omitted)
    assert omitted[0].diagnostic != "codex_rollout_conflict"
    assert omitted[0].endpoint is not None
    assert omitted[0].endpoint.cached_input_tokens == 10


def test_f03_counterless_authenticated_forty_advances_next_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=9), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=6)))
    write(path, task("c", 180, at=NOW - timedelta(seconds=3)))
    write(path, task("d", 210, at=NOW + timedelta(seconds=3), last=30))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=10)).isoformat(),
            completed_at=(NOW - timedelta(seconds=8)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(40),
            closed=True,
            stdout_turn="b",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a4",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            endpoint=_native(30),
            closed=True,
            stdout_turn="d",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(40)
    assert attempts[2].recovered is True
    assert attempts[2].endpoint == _native(40)
    assert attempts[2].endpoint != _native(80)
    assert attempts[3].endpoint == _native(30)


def test_f03_unproven_counterless_failure_does_not_claim_eighty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=9), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=6)))
    write(path, task("c", 180, at=NOW - timedelta(seconds=3)))
    write(path, task("d", 210, at=NOW + timedelta(seconds=3), last=30))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=10)).isoformat(),
            completed_at=(NOW - timedelta(seconds=8)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a4",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            endpoint=_native(30),
            closed=True,
            stdout_turn="d",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint is None
    assert attempts[2].endpoint != _native(80)
    assert attempts[3].endpoint == _native(30)


def test_f19_single_measurement_last_ten_keeps_forty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    write(path, task("b", 140, at=NOW - timedelta(seconds=3), last=10))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(70),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(40)
    assert attempts[2].endpoint == _native(70)


def test_f21_counterless_session_stdout_supersedes_stale_parser_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=3)))
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(140),
            closed=True,
            stdout_turn="b",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(210),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(140)
    assert attempts[2].endpoint == _native(210)
    assert attempts[2].diagnostic is None
    assert attempts[2].rollout is None or attempts[2].rollout.base == _native(140)


def test_f04_duplicate_notification_is_not_local_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    write(path, [task("global", 130, at=NOW - timedelta(seconds=4))[2]])
    failure = task("b", 140, at=NOW - timedelta(seconds=3))
    write(path, [*failure[:3], failure[2], *failure[3:]])
    write(path, task("c", 210, at=NOW + timedelta(seconds=3), last=70))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    failed = next(item for item in frozen.tasks if item.end and item.end.total_tokens == 140)
    assert failed.count == 1
    assert failed.last_local is None
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
            scope="turn",
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(70),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
            scope="turn",
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint is None
    assert attempts[1].recovered is False
    assert attempts[2].endpoint == _native(70)


def test_f04_explicit_zero_last_usage_remains_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3), last=100))
    write(path, task("b", 100, at=NOW, last=0))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic is None
    assert frozen.tasks[-1].count == 1
    assert frozen.tasks[-1].last_local == _native(0)
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
            scope="turn",
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint == _native(0)


def _token_count(total: dict[str, int], at: datetime, *, last: dict[str, int] | None = None):
    info: dict[str, object] = {"total_token_usage": total}
    if last is not None:
        info["last_token_usage"] = last
    return {
        "type": "event_msg",
        "timestamp": at.isoformat(),
        "payload": {"type": "token_count", "info": info},
    }


def test_f07_duplicate_optional_categories_merge_before_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    bootstrap = task("a", 100, at=NOW - timedelta(seconds=6), last=100)
    for record in bootstrap:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            info["total_token_usage"] = _cache_usage(100, 5)
            if isinstance(info.get("last_token_usage"), dict):
                info["last_token_usage"] = _cache_usage(100, 5)
    write(path, bootstrap)
    failed = task("b", 140, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *failed[:2],
            _token_count(usage(140), NOW - timedelta(seconds=3)),
            _token_count(_cache_usage(140, 20), NOW - timedelta(seconds=3)),
            failed[-1],
        ],
    )
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    recovered = next(item for item in frozen.tasks if item.end and item.end.total_tokens == 140)
    assert recovered.count == 1
    assert recovered.end is not None
    assert recovered.end.cached_input_tokens == 20
    attempts = [
        _attempt(
            endpoint=ProviderNativeUsage.model_validate(_cache_usage(100, 5)),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].recovered is True
    assert attempts[1].endpoint is not None
    assert attempts[1].endpoint.total_tokens == 40
    assert attempts[1].endpoint.cached_input_tokens == 15


def test_f07_duplicate_optional_categories_reject_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    failed = task("b", 140, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *failed[:2],
            _token_count(_cache_usage(140, 10), NOW - timedelta(seconds=3)),
            _token_count(_cache_usage(140, 20), NOW - timedelta(seconds=3)),
            failed[-1],
        ],
    )
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"


def test_f03_incompatible_reconstructed_predecessor_does_not_claim_eighty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=9), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=6)))
    write(path, task("c", 180, at=NOW - timedelta(seconds=3)))
    write(path, task("d", 210, at=NOW + timedelta(seconds=3), last=30))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=10)).isoformat(),
            completed_at=(NOW - timedelta(seconds=8)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            endpoint=_native(90),
            closed=True,
            stdout_turn="b",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a4",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            endpoint=_native(30),
            closed=True,
            stdout_turn="d",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[1].endpoint == _native(90)
    assert attempts[2].endpoint != _native(80)
    assert attempts[2].endpoint is None
    assert attempts[2].diagnostic == "codex_counter_discontinuity"
    assert attempts[3].endpoint == _native(30)


def test_f19_partial_rollout_keeps_complete_turn_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=3)))
    successor = task("c", 210, at=NOW + timedelta(seconds=3), last=70)
    write(
        path,
        [
            *successor[:2],
            _token_count(usage(150), NOW + timedelta(seconds=3)),
            *successor[2:],
        ],
    )
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(70),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[2].diagnostic != "codex_rollout_conflict"
    assert attempts[2].endpoint == _native(70)


def test_f19_partial_proof_exceeding_complete_stdout_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=6), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=3)))
    successor = task("c", 210, at=NOW + timedelta(seconds=3), last=60)
    write(
        path,
        [
            *successor[:2],
            _token_count(usage(150), NOW + timedelta(seconds=3)),
            *successor[2:],
        ],
    )
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="turn",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="turn",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            endpoint=_native(50),
            closed=True,
            stdout_turn="c",
            already_proven=True,
            scope="turn",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[2].diagnostic == "codex_rollout_conflict"
    assert attempts[2].endpoint is None
    with pytest.raises(ValueError):
        reconcile_complete_turn_amount(_native(50), _native(60))
    assert reconcile_complete_turn_amount(_native(70), _native(60)) == _native(70)
    proven = _native(70, cached=15)
    demonstrated = _native(60, cached=10)
    assert reconcile_complete_turn_amount(proven, demonstrated) == proven
    with pytest.raises(ValueError):
        reconcile_complete_turn_amount(_native(70, cached=15), _native(70, cached=10))


def test_f28_session_last_increment_after_counterless_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=9), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=6)))
    write(path, task("c", 180, at=NOW - timedelta(seconds=3), last=10))
    write(path, task("d", 210, at=NOW + timedelta(seconds=3), last=30))
    attempts = [
        _attempt(
            endpoint=_native(100),
            closed=True,
            stdout_turn="a",
            already_proven=True,
            scope="session",
            launch_at=(NOW - timedelta(seconds=10)).isoformat(),
            completed_at=(NOW - timedelta(seconds=8)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            scope="session",
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            scope="session",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a4",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            endpoint=_native(210),
            closed=True,
            stdout_turn="d",
            already_proven=True,
            scope="session",
            launch_at=(NOW + timedelta(seconds=2)).isoformat(),
            completed_at=(NOW + timedelta(seconds=4)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    assert attempts[2].recovered is True
    assert attempts[2].endpoint == _native(180)
    assert attempts[2].rollout is not None
    assert attempts[2].rollout.base == _native(170)
    assert attempts[3].endpoint == _native(210)


@pytest.mark.parametrize("increments", [(50, 30, 30), (30, 50, 30)])
@pytest.mark.parametrize("suffix", [False, True])
def test_f07_later_duplicate_cannot_clear_first_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, increments: tuple[int, ...], suffix: bool
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=4)))
    write(path, task("b", None, at=NOW - timedelta(seconds=2)))
    records = task("c", None)
    notices = [_token_count(usage(170), NOW, last=usage(n)) for n in increments]
    if suffix:
        notices.append(_token_count(usage(180), NOW, last=usage(10)))
    write(path, [*records[:-1], *notices, records[-1]])
    attempts = [
        _attempt(
            stdout_turn="a", scope="turn", endpoint=_native(100), already_proven=True, closed=True
        ),
        _attempt(
            attempt_id="a2",
            previous_attempt_id="a1",
            causal_order=2,
            bootstrap=False,
            stdout_turn="b",
            scope="turn",
            endpoint=_native(40),
            already_proven=True,
            closed=True,
        ),
        _attempt(
            attempt_id="a3",
            previous_attempt_id="a2",
            causal_order=3,
            bootstrap=False,
            stdout_turn="c",
            scope="turn",
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[-1]
    assert failed.closed
    assert failed.endpoint == (_native(10) if suffix else None)
    assert failed.recovered_end == _native(180 if suffix else 170)
    assert failed.diagnostic == (
        "codex_rollout_attribution_gap" if suffix else "codex_counter_discontinuity"
    )


@pytest.mark.parametrize("increments", [(10, 50), (50, 10)])
def test_f07_check_each_repeated_increment_against_same_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, increments: tuple[int, ...]
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    records = task("b", None)
    notices = [_token_count(usage(140), NOW, last=usage(n)) for n in increments]
    write(path, [*records[:-1], *notices, records[-1]])
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"
    assert [item.turn_key for item in frozen.tasks] == [session_key("a")]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_f07_live_repeated_increment_after_global_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool, conflict: bool
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    records = task("b", None)
    increments = [_cache_usage(10, 3), usage(50 if conflict else 10)]
    if reverse:
        increments.reverse()
    notices = [_token_count(_cache_usage(180, 23), NOW, last=last) for last in increments]
    write(path, [_token_count(usage(130), NOW), *records[:-1], *notices, records[-1]])
    result = codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn="b")
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.count == 1
    assert interval.endpoint_closed and not interval.complete
    assert interval.end == _native(180, cached=23)
    # An unmeasured gap retains only the closed endpoint for the next attempt.
    assert interval.base == (interval.end if conflict else _native(170, cached=20))


@pytest.mark.parametrize("order", ["".join(p) for p in permutations("abc")])
@pytest.mark.parametrize("cache", [22, 23])
def test_f07_enriched_endpoint_rechecks_conflicting_increments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, cache: int
) -> None:
    path = local(tmp_path, monkeypatch)
    at = NOW - timedelta(seconds=3)
    prior = task("a", None, at=at)
    write(path, [*prior[:-1], _token_count(_cache_usage(100, 20), at), prior[-1]])
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    records = task("b", None)
    notices = {
        "a": _token_count(usage(180), NOW, last=_cache_usage(10, 3)),
        "b": _token_count(usage(180), NOW, last=usage(50)),
        "c": _token_count(_cache_usage(180, cache), NOW, last=usage(50)),
    }
    write(path, [*records[:-1], *(notices[key] for key in order), records[-1]])
    result = codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn="b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    if cache == 22:
        assert (result.get("usage_rollout_error"), frozen.diagnostic) == (
            "codex_rollout_attribution_gap",
            "codex_rollout_attribution_gap",
        )
        assert "usage_rollout" not in result
        assert [item.turn_key for item in frozen.tasks] == [session_key("a")]
        return
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.complete and interval.count == 1
    assert interval.base == _native(100, cached=20)
    assert frozen.diagnostic is None
    _, recovered = frozen.tasks
    assert interval.end == recovered.end == _native(180, cached=23)
    assert recovered.first_last_conflict and recovered.last_local is None


@pytest.mark.parametrize(
    ("increment", "span", "valid"),
    [
        ((3, 2, 4), (2, 2, 4), False),
        ((3, 2, 4), (3, 1, 4), False),
        ((3, 2, 4), (3, 2, 3), False),
        ((3, None, 4), (74, 2, 4), False),
        ((None, 2, 4), (3, 73, 4), False),
        ((3, 2, 4), (38, 38, 4), False),
        ((3, 2, 4), (3, 2, 75), False),
        ((3, 2, 4), (38, 37, 74), True),
        ((3, None, 4), (73, 7, 4), True),
        ((None, 2, 4), (8, 72, 4), True),
    ],
)
def test_f07_late_categories_after_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, increment, span, valid
) -> None:
    def categories(read, write_count, reasoning):
        return dict(
            cached_input_tokens=read,
            cache_write_input_tokens=write_count,
            reasoning_output_tokens=reasoning,
        )

    path = local(tmp_path, monkeypatch)
    at = NOW - timedelta(seconds=3)
    prior = task("a", None, at=at)
    origin = {**usage(100), **categories(0, 0, 0)}
    write(path, [*prior[:-1], _token_count(origin, at), prior[-1]])
    records = task("b", None)
    end = dict(input_tokens=180, output_tokens=80)
    # The detailed increment arrives after two conflicting notices. The
    # final notice supplies only the endpoint categories for the 80/80 span.
    notices = [
        _token_count(end, NOW, last=usage(10)),
        _token_count(end, NOW, last=usage(50)),
        _token_count(
            end, NOW, last=dict(input_tokens=10, output_tokens=10, **categories(*increment))
        ),
        _token_count({**end, **categories(*span)}, NOW),
    ]
    write(path, [*records[:-1], *notices, records[-1]])
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == (None if valid else "codex_rollout_attribution_gap")
    assert len(frozen.tasks) == (2 if valid else 1)
    if valid:
        assert frozen.tasks[-1].first_last_conflict
        assert frozen.tasks[-1].last_local is None


@pytest.mark.parametrize("order", ["".join(p) for p in permutations("abc")])
@pytest.mark.parametrize("writes", [42, 45])
def test_f07_joint_cache_constraints(tmp_path, monkeypatch, order, writes):
    path = local(tmp_path, monkeypatch)
    at = NOW - timedelta(seconds=3)
    prior = task("a", None, at=at)
    origin = dict(_cache_usage(100, 20), cache_write_input_tokens=10)
    write(path, [*prior[:-1], _token_count(origin, at), prior[-1]])
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    records = task("b", None)
    end = dict(_cache_usage(180, 60), cache_write_input_tokens=writes)
    notices = {
        "a": _token_count(usage(180), NOW, last=_cache_usage(10, 1)),
        "b": _token_count(usage(180), NOW, last=dict(usage(10), cache_write_input_tokens=1)),
        "c": _token_count(end, NOW, last=usage(50)),
    }
    write(path, [*records[:-1], *(notices[key] for key in order), records[-1]])
    captured = codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn="b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    # The sparse pair needs eight inputs outside cache. The span has eight or five.
    if writes == 45:
        assert (captured.get("usage_rollout_error"), frozen.diagnostic) == (
            "codex_rollout_attribution_gap",
        ) * 2
        assert "usage_rollout" not in captured
        assert [t.turn_key for t in frozen.tasks] == [session_key("a")]
    else:
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert interval.complete and interval.count == 1
        assert frozen.diagnostic is None
        _, recovered = frozen.tasks
        assert interval.end == recovered.end == ProviderNativeUsage.model_validate(end)
        assert recovered.first_last_conflict and recovered.last_local is None


@pytest.mark.parametrize("reverse", [False, True])
def test_f04_direct_increment_preserves_original_endpoints(tmp_path, monkeypatch, reverse):
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    records = task("b", None)
    notices = [_token_count(usage(110), NOW, last=v) for v in (_cache_usage(10, 3), usage(10))]
    write(path, [*records[:-1], *(reversed(notices) if reverse else notices), records[-1]])
    result = codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn="b")
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.base == _native(100)
    assert interval.end == _native(110)
    assert interval.local_increment == _native(10, cached=3)
    raw = interval.model_dump()
    with pytest.raises(ValueError):
        RolloutInterval.model_validate({**raw, "local_increment": _cache_usage(9, 3)})
    # Even without a category at the origin, the increment must fit the end.
    with pytest.raises(ValueError):
        RolloutInterval.model_validate({**raw, "end": _cache_usage(110, 2)})
    del raw["local_increment"]
    assert RolloutInterval.model_validate(raw).model_dump() == raw


@pytest.mark.parametrize("reverse", [False, True])
def test_f07_merged_cache_must_fit_existing_span(tmp_path, monkeypatch, reverse):
    path = local(tmp_path, monkeypatch)
    at = NOW - timedelta(seconds=3)
    prior = task("a", None, at=at)
    origin = dict(_cache_usage(100, 20), cache_write_input_tokens=10)
    write(path, [*prior[:-1], _token_count(origin, at), prior[-1]])
    records = task("b", None)
    end = dict(_cache_usage(180, 60), cache_write_input_tokens=45)
    increments = [_cache_usage(10, 1), dict(usage(10), cache_write_input_tokens=1)]
    if reverse:
        increments.reverse()
    write(path, [*records[:-1], *(_token_count(end, NOW, last=v) for v in increments), records[-1]])
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"
    assert [t.turn_key for t in frozen.tasks] == [session_key("a")]
