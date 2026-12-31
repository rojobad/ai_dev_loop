"""F-01/02. Private local rollouts use synthetic timestamps and identities."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from ai_dev_loop.scheduler.application import codex_rollout
from ai_dev_loop.scheduler.domain.codex_usage import RolloutInterval, difference

SID = "019def00-0000-0000-0000-0000000000aa"
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)


def usage(n):
    return dict(input_tokens=n, output_tokens=0, total_tokens=n)


def task(turn, total, *, at=NOW, last=None, closed=True, model="gpt-5.5"):
    def event(kind, **fields):
        return {
            "type": "event_msg",
            "timestamp": at.isoformat(),
            "payload": {"type": kind, **fields},
        }

    records = [
        event("task_started", turn_id=turn),
        dict(
            type="turn_context", timestamp=at.isoformat(), payload=dict(model=model, turn_id=turn)
        ),
    ]
    if total is not None:
        info = dict(total_token_usage=usage(total))
        if last is not None:
            info["last_token_usage"] = usage(last)
        records.append(event("token_count", info=info))
    if closed:
        records.append(event("task_complete", turn_id=turn, last_agent_message="PRIVATE-DECOY"))
    return records


def write(path, records, *, sid=SID):
    if not path.exists():
        records = [dict(type="session_meta", payload=dict(id=sid)), *records]
    with path.open("a") as stream:
        for record in records:
            stream.write(json.dumps(record) + "\n")
    path.chmod(0o600)


def local(tmp_path, monkeypatch, sid=SID):
    home = tmp_path / "private"
    home.mkdir(mode=0o700, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    folder = home / "sessions/2026/12/23"
    folder.mkdir(parents=True, exist_ok=True)
    for directory in (folder, *folder.parents[:3]):
        directory.chmod(0o700)
    return folder / f"rollout-2026-12-23T12-00-00-{sid}.jsonl"


def read(invocation):
    return codex_rollout.capture(invocation, SID, stop=NOW + timedelta(seconds=4), turn="b")


@pytest.fixture
def anchored(tmp_path, monkeypatch):
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    return path, invocation


@pytest.mark.parametrize(
    ("total", "closed", "expected"), [(140, True, 40), (140, False, 40), (100, True, 0)]
)
def test_f01_f02_extension_quota_repeat_and_zero(anchored, total, closed, expected):
    path, invocation = anchored
    records = task("b", total, last=expected, closed=closed)
    records.insert(3, records[2])
    write(path, [*records, dict(type="response_item", payload={"text": "PRIVATE-DECOY"})])
    result = read(invocation)
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.complete is closed
    assert difference(interval.end, interval.base).total_tokens == expected
    assert "PRIVATE-DECOY" not in json.dumps(result) and SID not in json.dumps(result)


@pytest.mark.parametrize(
    "case",
    [
        "truncated",
        "mutated",
        "session",
        "model",
        "foreign",
        "foreign_thread",
        "concurrent",
        "late",
        "missing",
        "malformed",
        "budget",
        "last",
        "symlink",
        "duplicate",
        "rewritten",
    ],
)
def test_f01_f02_unverified(anchored, case, monkeypatch, tmp_path):
    path, invocation = anchored
    records = task("b", 140, last=40)
    if case == "truncated":
        path.write_bytes(b"")
    if case == "mutated":
        path.write_bytes(path.read_bytes().replace(b"100", b"110"))
    if case == "session":
        invocation = {"model": "gpt-5.5", "usage_window_start": invocation["usage_window_start"]}
        path.unlink()
    if case == "model":
        records[1]["payload"]["model"] = "foreign"
    if case == "foreign":
        records[2]["payload"]["turn_id"] = "other"
    if case == "foreign_thread":
        records[2]["payload"]["thread_id"] = "other"
    if case == "concurrent":
        records.insert(2, task("c", 140)[0])
    if case == "late":
        records = task("b", 140, at=NOW + timedelta(hours=1))
    if case == "missing":
        records = task("b", None)
    if case == "last":
        records = task("b", 140, last=50)
    write(path, records, sid="wrong")
    if case == "malformed":
        with path.open("ab") as stream:
            stream.write(b"{\n")
    if case == "budget":
        monkeypatch.setattr(codex_rollout, "_SECONDS", 0)
    if case == "symlink":
        external = tmp_path / "external"
        path.rename(external)
        path.symlink_to(external)
    if case == "duplicate":
        path.with_name("rollout-other-" + SID + ".jsonl").write_bytes(path.read_bytes())
    if case == "rewritten":
        original = codex_rollout.os.pread

        def change(*args):
            data = original(*args)
            with path.open("ab") as stream:
                stream.write(b"{}\n")
            return data

        monkeypatch.setattr(codex_rollout.os, "pread", change)
    assert "usage_rollout" not in read(invocation)


def test_f02_missing_task_boundary_only_uses_in_task_increments(anchored):
    path, invocation = anchored
    write(path, task("gap", None, at=NOW - timedelta(seconds=2)))
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, task("b", 140, last=10, closed=False))
    assert read(invocation) == {"usage_rollout_error": "codex_rollout_attribution_gap"}
    write(path, task("b", 155, last=15)[2:])
    measured = RolloutInterval.model_validate(read(invocation)["usage_rollout"])
    assert not measured.complete
    assert difference(measured.end, measured.base).total_tokens == 15


def test_f02_stale_quota_snapshot_is_not_zero(anchored):
    path, invocation = anchored
    write(path, task("b", 100, last=30))
    assert "usage_rollout" not in read(invocation)


def test_f03_checkpoint_schema():
    from ai_dev_loop.paths import schema_path
    from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint, SdkUsageDiscovery

    schema = json.loads(schema_path("scheduler-cursor-usage-checkpoint-v1.json").read_text())
    schema.pop("$schema", None)
    assert schema == SdkUsageCheckpoint.model_json_schema()
    discovery = json.loads(schema_path("scheduler-cursor-usage-discovery-v1.json").read_text())
    assert discovery == SdkUsageDiscovery.model_json_schema()


@pytest.mark.parametrize("resume", [True, False])
def test_r01_global_update_is_not_target_usage(anchored, resume):
    path, invocation = anchored
    if not resume:
        path.unlink()
        invocation.pop("session_id")
        invocation.pop("usage_prefix")
    write(path, [task("global", 130)[2], *task("b", 140, last=10)])
    result = read(invocation)
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert difference(interval.end, interval.base).total_tokens == 10
    assert not interval.complete


@pytest.mark.parametrize("endpoint", [None, 130, 140])
def test_r01_no_proof_after_global_update(anchored, endpoint):
    path, invocation = anchored
    write(path, [task("global", 130)[2], *task("b", endpoint)])
    assert read(invocation) == {"usage_rollout_error": "codex_rollout_global_gap"}


@pytest.mark.parametrize("mutate", [False, True])
def test_r01_malformed_line_requires_stable_read(anchored, monkeypatch, mutate):
    path, invocation = anchored
    write(path, [task("global", 130)[2], *task("b", 140, last=10)])
    with path.open("ab") as stream:
        stream.write(b'{"type":\n')
    original = codex_rollout._rollout_fd
    opens = 0

    def reopen(*args):
        nonlocal opens
        opens += 1
        if mutate and opens == 2:
            path.write_bytes(path.read_bytes().replace(b"130", b"120"))
        return original(*args)

    monkeypatch.setattr(codex_rollout, "_rollout_fd", reopen)
    result = codex_rollout.capture(
        invocation,
        SID,
        stop=NOW + timedelta(seconds=4),
        turn="b",
        has_stdout=True,
        stdout_endpoint=codex_rollout._usage(usage(140)),
    )
    assert opens == 2
    assert result == {
        "usage_rollout_error": "codex_rollout_unverified"
        if mutate
        else "codex_rollout_attribution_gap"
    }


@pytest.mark.parametrize(
    "case", ["closed", "open", "implicit", "ambiguous", "foreign", "unchanged", "decrease"]
)
def test_r15_global_gap_worker_endpoint(anchored, case):
    path, invocation = anchored
    total = {"unchanged": 130, "decrease": 120}.get(case, 140)
    write(path, [task("global", 130)[2], *task("b", total, closed=case != "open")])
    result = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW + timedelta(seconds=4),
        turn={"implicit": None, "foreign": "c"}.get(case, "b"),
        ambiguous_turn=case == "ambiguous",
    )
    if case != "closed":
        assert "usage_rollout" not in result
        return
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.endpoint_closed and not interval.complete
    assert interval.end == interval.base and interval.end.total_tokens == 140


def test_r02_cutoff_schema(anchored):
    from ai_dev_loop.paths import schema_path
    from ai_dev_loop.scheduler.domain.codex_usage import StoppedRolloutV1

    path, invocation = anchored
    write(path, task("b", 140, last=40))
    interval = RolloutInterval.model_validate(read(invocation)["usage_rollout"])
    schema = json.loads(schema_path("scheduler-codex-usage-stopped-v1.json").read_text())
    assert schema == StoppedRolloutV1.model_json_schema()
    with pytest.raises(ValueError):
        StoppedRolloutV1(launch_digest="a" * 64, stop=interval.start, usage_rollout=interval)
    receipt = StoppedRolloutV1(launch_digest="a" * 64, stop=interval.stop, usage_rollout=interval)
    assert StoppedRolloutV1.model_validate_json(receipt.model_dump_json()) == receipt


@pytest.mark.parametrize("resume", [True, False])
def test_r01_contradiction_is_negative_evidence(anchored, resume):
    path, invocation = anchored
    if not resume:
        path.unlink()
        invocation.pop("session_id")
        invocation.pop("usage_prefix")
    write(path, [task("global", 130)[2], *task("b", 140, last=40)])
    assert read(invocation) == {"usage_rollout_error": "codex_rollout_attribution_gap"}


@pytest.mark.parametrize("total", [100, 130])
def test_r14_repeated_global_notifications(anchored, total):
    path, invocation = anchored
    snapshot = task("global", total)[2]
    write(path, [snapshot, snapshot, *task("b", 140)])
    if total != 100:
        assert read(invocation) == {"usage_rollout_error": "codex_rollout_global_gap"}
        return
    interval = RolloutInterval.model_validate(read(invocation)["usage_rollout"])
    assert interval.complete
    assert difference(interval.end, interval.base).total_tokens == 40


def _zero_notice():
    return {
        "type": "event_msg",
        "timestamp": NOW.isoformat(),
        "payload": {"type": "token_count", "info": {"total_token_usage": usage(0)}},
    }


@pytest.mark.parametrize("last", [None, 10])
def test_r14_bootstrap_zero_notifications_keep_fresh_origin(tmp_path, monkeypatch, last):
    path = local(tmp_path, monkeypatch)
    write(path, [_zero_notice(), _zero_notice(), *task("b", 140, last=last)])
    result = codex_rollout.capture(
        {"model": "gpt-5.5", "usage_window_start": NOW.isoformat()},
        SID,
        stop=NOW + timedelta(seconds=4),
        turn="b",
    )
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert interval.complete
    assert difference(interval.end, interval.base).total_tokens == 140
    assert interval.base.total_tokens == 0


def test_r14_bootstrap_external_increase_keeps_only_task_delta(tmp_path, monkeypatch):
    path = local(tmp_path, monkeypatch)
    write(path, [task("global", 130)[2], *task("b", 140, last=10)])
    result = codex_rollout.capture(
        {"model": "gpt-5.5", "usage_window_start": NOW.isoformat()},
        SID,
        stop=NOW + timedelta(seconds=4),
        turn="b",
    )
    interval = RolloutInterval.model_validate(result["usage_rollout"])
    assert not interval.complete
    assert difference(interval.end, interval.base).total_tokens == 10


def test_r14_bootstrap_zero_notifications_without_measurement_stay_unknown(tmp_path, monkeypatch):
    path = local(tmp_path, monkeypatch)
    write(path, [_zero_notice(), _zero_notice(), *task("b", None)])
    result = codex_rollout.capture(
        {"model": "gpt-5.5", "usage_window_start": NOW.isoformat()},
        SID,
        stop=NOW + timedelta(seconds=4),
        turn="b",
        has_stdout=False,
    )
    assert "usage_rollout" not in result


def test_r15_unclosed_prefix_then_two_distinct_successors(anchored):
    path, invocation = anchored
    write(path, task("failed", 140, at=NOW - timedelta(seconds=2), closed=False))
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, [*task("b", 150, closed=False), *task("b", 210)[2:]])
    assert codex_rollout.capture(invocation, SID, stop=NOW + timedelta(seconds=1)) == {
        "usage_rollout_error": "codex_rollout_attribution_gap"
    }
    measured = RolloutInterval.model_validate(read(invocation)["usage_rollout"])
    assert not measured.complete and measured.endpoint_closed
    legacy = measured.model_dump(exclude={"closed_after_gap"})
    previous = RolloutInterval.model_validate(legacy)
    assert previous.model_dump() == legacy and not previous.endpoint_closed
    with pytest.raises(ValueError):
        RolloutInterval.model_validate({**measured.model_dump(), "complete": True})
    assert difference(measured.end, measured.base).total_tokens == 60
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW + timedelta(seconds=1)).isoformat()
    write(path, task("c", 240, at=NOW + timedelta(seconds=2)))
    following = codex_rollout.capture(invocation, SID, stop=NOW + timedelta(seconds=3), turn="c")
    interval = RolloutInterval.model_validate(following["usage_rollout"])
    assert interval.complete
    assert difference(interval.end, interval.base).total_tokens == 30


@pytest.mark.parametrize(
    "turn,closed,stdout,accepted",
    [
        ("a", True, True, True),
        (None, True, True, False),
        ("other", True, True, False),
        ("a", False, True, False),
        ("a", True, False, False),
    ],
)
def test_r20_bootstrap_closure_requires_explicit_binding(
    tmp_path, monkeypatch, turn, closed, stdout, accepted
):
    from ai_dev_loop.scheduler.domain.codex_usage import RolloutClosure, session_key

    path = local(tmp_path, monkeypatch)
    write(path, task("a", None, closed=closed))
    result = codex_rollout.capture(
        {"usage_window_start": NOW.isoformat(), "model": "gpt-5.5"},
        SID,
        stop=NOW + timedelta(seconds=1),
        turn=turn,
        has_stdout=stdout,
    )
    assert ("usage_fallback_task" in result) == accepted
    assert "usage_rollout_base" not in result
    if accepted:
        closure = RolloutClosure.model_validate(result["usage_fallback_task"])
        assert closure.prior is None and closure.turn_key == session_key("a")
        assert closure.prefix.size == path.stat().st_size
        assert "PRIVATE-DECOY" not in json.dumps(result)


@pytest.mark.parametrize("foreign", [True, False])
def test_r01_incomplete_tail_cannot_prove_usage_or_clear_a_gap(anchored, foreign):
    path, invocation = anchored
    if foreign:
        write(path, task("foreign", 130))
    write(path, task("b", 140))
    with path.open("ab") as stream:
        stream.write(b'{"type":')
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), has_stdout=True, ambiguous_turn=True
    )
    assert result == {
        "usage_rollout_error": "codex_rollout_attribution_gap"
        if foreign
        else "codex_rollout_unverified"
    }


@pytest.mark.parametrize("closed", [False, True])
def test_r15_only_a_verified_close_survives_a_missing_start(anchored, closed):
    path, invocation = anchored
    write(path, task("failed", None, at=NOW - timedelta(seconds=2)))
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, task("b", 210, closed=closed))
    result = read(invocation)
    if closed:
        interval = RolloutInterval.model_validate(result["usage_rollout"])
        assert interval.endpoint_closed and not interval.complete
        assert interval.end.total_tokens == 210
        assert interval.first_local is None
    else:
        assert result == {"usage_rollout_error": "codex_rollout_attribution_gap"}
    ambiguous = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), ambiguous_turn=True
    )
    assert "usage_rollout" not in ambiguous


@pytest.mark.parametrize("suffix", [b'{"type":', b'{"type":\n', b'{"type":"event_msg"}\n'])
def test_r01_damaged_suffix_preserves_only_baseline(anchored, suffix):
    path, invocation = anchored
    write(path, task("other", 130, at=NOW - timedelta(seconds=2)))
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, task("b", None))
    with path.open("ab") as stream:
        stream.write(suffix)
    result = codex_rollout.capture(
        invocation, SID, stop=NOW + timedelta(seconds=4), turn="b", has_stdout=True
    )
    assert set(result) == {"usage_rollout_base", "usage_rollout_error"}
    assert result["usage_rollout_error"] == "codex_rollout_corrupt"
    assert result["usage_rollout_base"]["total_tokens"] == 130


@pytest.mark.parametrize("mutate", [False, True])
def test_r01_launch_rechecks_damaged_prefix(anchored, monkeypatch, mutate):
    path, _ = anchored
    write(path, task("other", 130, at=NOW - timedelta(seconds=2)))
    with path.open("ab") as stream:
        stream.write(b'{"type":\n')
    original = codex_rollout._rollout_fd
    opens = 0

    def reopen(*args):
        nonlocal opens
        opens += 1
        if mutate and opens == 2:
            path.write_bytes(path.read_bytes().replace(b"130", b"120"))
        return original(*args)

    monkeypatch.setattr(codex_rollout, "_rollout_fd", reopen)
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    assert opens == 2
    assert "usage_prefix" not in invocation
    if mutate:
        assert "usage_prefix_base" not in invocation
    else:
        assert invocation["usage_prefix_base"]["total_tokens"] == 130


@pytest.mark.parametrize("case", ["missing_total", "unbound", "out_of_order"])
def test_r01_launch_structural_damage(anchored, case):
    path, _ = anchored
    other = task("other", 130, at=NOW - timedelta(seconds=2))
    bad = task("other", 130)[2]
    if case == "missing_total":
        bad["payload"]["info"] = {}
    elif case == "unbound":
        bad = other[-1]
    else:
        bad["timestamp"] = (NOW - timedelta(seconds=4)).isoformat()
    write(path, [*other, bad])
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    assert invocation["usage_prefix_base"]["total_tokens"] == 130
    assert "usage_prefix" not in invocation


def test_r01_valid_metadata_only_launch_keeps_measured_partial(tmp_path, monkeypatch):
    path = local(tmp_path, monkeypatch)
    write(path, [])
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    write(path, [*task("b", 130, closed=False), *task("b", 140, last=10)[2:]])
    result = RolloutInterval.model_validate(read(invocation)["usage_rollout"])
    assert not result.complete
    assert difference(result.end, result.base).total_tokens == 10
