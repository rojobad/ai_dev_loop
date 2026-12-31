"""I-01..07 parameterized Codex attribution oracles. Inputs only; no resolved state."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from itertools import permutations
from pathlib import Path

import pytest
from tests.unit.scheduler.test_phase31_1_deltas import bound, vector
from tests.unit.scheduler.test_phase31_2_evidence import SID, local, task, usage, write
from tests.unit.scheduler.test_phase31_5_codex_recovery import (
    NOW,
    _attempt,
    _cache_usage,
    _native,
    _token_count,
)

from ai_dev_loop.scheduler.application import codex_rollout
from ai_dev_loop.scheduler.application.codex_rollout_recovery import recover_codex_attempts
from ai_dev_loop.scheduler.domain.codex_attribution import (
    AttributionGap,
    ChainState,
    SpanConstraint,
    category_counts,
    observe_chain_point,
    revalidate_enriched_point,
    revalidate_spans,
    scopes_conflict,
)
from ai_dev_loop.scheduler.domain.codex_usage import (
    RolloutInterval,
    RolloutPrefix,
    attribute,
    difference,
    merge_snapshot,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage

ORDERS = tuple("".join(item) for item in permutations("abc"))
P1_RAW = {
    "a": (usage(180), _cache_usage(10, 3)),
    "b": (usage(180), usage(50)),
    "c": (_cache_usage(180, 2), usage(10)),
}


def _anchor_after_prior(path: Path, prior_total: int = 100):
    write(path, task("a", prior_total, at=NOW - timedelta(seconds=3)))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    return invocation, start


def _write_notices(path: Path, turn: str, notices: list[tuple[dict, dict | None]], *, at=NOW):
    records = task(turn, None, at=at)
    events = [_token_count(total, at, last=last) for total, last in notices]
    write(path, [*records[:-1], *events, records[-1]])


def _capture(invocation, start, turn: str):
    return codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn=turn)


def _session_attempt(**overrides):
    values = dict(scope="session")
    values.update(overrides)
    return _attempt(**values)


@pytest.mark.parametrize("order", ORDERS, ids=[f"P1-{order}" for order in ORDERS])
@pytest.mark.parametrize(
    "duplicate", [None, "a", "b", "c"], ids=["once", "dup-a", "dup-b", "dup-c"]
)
def test_p1_impossible_cache_is_order_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, duplicate: str | None
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    sequence = list(order)
    if duplicate is not None:
        sequence.append(duplicate)
    _write_notices(path, "b", [P1_RAW[key] for key in sequence])
    captured = _capture(invocation, start, "b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert captured.get("usage_rollout_error") == "codex_rollout_attribution_gap"
    assert "usage_rollout" not in captured
    assert frozen.diagnostic == "codex_rollout_attribution_gap"
    assert [item.turn_key for item in frozen.tasks] == [session_key("a")]


@pytest.mark.parametrize("order", ORDERS, ids=[f"P2-{order}" for order in ORDERS])
@pytest.mark.parametrize("cache", [22, 23], ids=["cache-22", "cache-23"])
def test_p2_joint_endpoint_constraints(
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
    notices = {
        "a": (usage(180), _cache_usage(10, 3)),
        "b": (usage(180), usage(50)),
        "c": (_cache_usage(180, cache), usage(50)),
    }
    _write_notices(path, "b", [notices[key] for key in order])
    captured = _capture(invocation, start, "b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    if cache == 22:
        assert captured.get("usage_rollout_error") == "codex_rollout_attribution_gap"
        assert frozen.diagnostic == "codex_rollout_attribution_gap"
        assert [item.turn_key for item in frozen.tasks] == [session_key("a")]
        return
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.end == _native(180, cached=23)
    assert frozen.diagnostic is None
    assert frozen.tasks[-1].first_last_conflict
    assert frozen.tasks[-1].last_local is None


@pytest.mark.parametrize("reverse", [False, True], ids=["rich-first", "poor-first"])
@pytest.mark.parametrize("end", [110, 140], ids=["end-110", "end-140"])
def test_p3_compatible_notices_enrich_only_matching_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool, end: int
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    notices = [
        (_cache_usage(end, 8), _cache_usage(10, 3)),
        (_cache_usage(end, 8), usage(10)),
    ]
    if reverse:
        notices.reverse()
    _write_notices(path, "b", notices)
    captured = _capture(invocation, start, "b")
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    amount = difference(interval.end, interval.base)
    assert interval.base == _native(100)
    assert interval.end.input_tokens == end
    if end == 110:
        assert amount.input_tokens == 10
        source = interval.local_increment or amount
        assert merge_snapshot(amount, source).cached_input_tokens == 3
    else:
        assert amount.input_tokens == 40
        if interval.local_increment is not None:
            assert interval.local_increment.input_tokens != 40


def test_p3_endpoint_cache_cannot_accept_larger_local_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    _write_notices(path, "b", [(_cache_usage(110, 2), _cache_usage(10, 3))])
    captured = _capture(invocation, start, "b")
    assert captured.get("usage_rollout_error") == "codex_rollout_attribution_gap"
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"


@pytest.mark.parametrize("reverse", [False, True], ids=["cache-first", "plain-first"])
@pytest.mark.parametrize("copies", [1, 2], ids=["one-plain", "two-plain"])
@pytest.mark.parametrize("empties", [0, 1, 3], ids=["empty-0", "empty-1", "empty-3"])
@pytest.mark.parametrize("with_cache", [True, False], ids=["cache-3", "cache-unknown"])
def test_t1_empty_tail_freezes_closed_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reverse: bool,
    copies: int,
    empties: int,
    with_cache: bool,
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("origin", 0, at=NOW - timedelta(seconds=3), last=0))
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    codex_rollout.anchor(invocation)
    start = NOW - timedelta(seconds=1)
    invocation["usage_window_start"] = start.isoformat()
    records = task("a", None, at=NOW)
    rich_last = _cache_usage(100, 3) if with_cache else usage(100)
    notices = [(usage(100) if not with_cache else _cache_usage(100, 3), rich_last)]
    notices.extend([(usage(100), usage(100))] * copies)
    if reverse:
        notices = notices[1:] + notices[:1]
        if copies == 2:
            notices = [notices[0], notices[1], notices[2]]
    events = [_token_count(total, NOW, last=last) for total, last in notices]
    trailing: list[dict] = []
    for index in range(empties):
        trailing.extend(task(f"gap{index}", None, at=NOW + timedelta(seconds=index + 1)))
    write(path, [*records[:-1], *events, records[-1], *trailing])
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=start,
        stop=NOW + timedelta(seconds=empties + 1),
        turn="a",
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    amount = difference(interval.end, interval.base)
    frozen_amount = (
        merge_snapshot(amount, interval.local_increment) if interval.local_increment else amount
    )
    assert interval.end.input_tokens == 100
    assert frozen_amount.input_tokens == 100
    if with_cache:
        assert frozen_amount.cached_input_tokens == 3
        assert interval.local_increment is not None
        assert interval.local_increment.cached_input_tokens == 3
    else:
        assert frozen_amount.cached_input_tokens is None
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    target = next(item for item in frozen.tasks if item.turn_key == session_key("a"))
    assert target.end is not None and target.end.input_tokens == 100
    if with_cache:
        last = target.last_local or target.first_last
        assert last is not None and last.cached_input_tokens == 3


@pytest.mark.parametrize(
    "duplicate",
    [(), (0,), (1,), (0, 1)],
    ids=["no-dup", "dup-init", "dup-fail", "dup-both"],
)
def test_t2_duplicate_notices_do_not_shrink_demonstrated_amount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duplicate: tuple[int, ...]
) -> None:
    path = local(tmp_path, monkeypatch)
    first = task("a", None, at=NOW - timedelta(seconds=6))
    write(
        path,
        [
            *first[:-1],
            *(
                [_token_count(usage(100), NOW - timedelta(seconds=6), last=usage(100))]
                * (2 if 0 in duplicate else 1)
            ),
            first[-1],
        ],
    )
    second = task("b", None, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *second[:-1],
            *(
                [_token_count(usage(140), NOW - timedelta(seconds=3), last=usage(40))]
                * (2 if 1 in duplicate else 1)
            ),
            second[-1],
        ],
    )
    write(path, task("c", 210, at=NOW, last=70))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert [item.end.input_tokens for item in frozen.tasks if item.end] == [100, 140, 210]


@pytest.mark.parametrize("k", [0, 1, 2, 5], ids=[f"G1-k{k}" for k in (0, 1, 2, 5)])
def test_g1_floor_survives_unmeasured_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, k: int
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", 170, at=NOW - timedelta(seconds=6), last=70))
    for index in range(k):
        write(
            path,
            task(
                f"gap{index}", None, at=NOW - timedelta(seconds=5) + timedelta(milliseconds=index)
            ),
        )
    disputed_at = NOW
    records = task("d", None, at=disputed_at)
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(150), disputed_at, last=usage(10)),
            _token_count(usage(180), disputed_at, last=usage(10)),
            records[-1],
        ],
    )
    write(path, task("e", 210, at=NOW + timedelta(seconds=4), last=30))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(100),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        )
    ]
    previous = "a1"
    order = 2
    attempts.append(
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id=previous,
            causal_order=order,
            stdout_turn="b",
            endpoint=_native(170),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        )
    )
    previous = "a2"
    order = 3
    for index in range(k):
        attempt_id = f"g{index}"
        attempts.append(
            _session_attempt(
                attempt_id=attempt_id,
                bootstrap=False,
                previous_attempt_id=previous,
                causal_order=order,
                stdout_turn=f"gap{index}",
                launch_at=(NOW - timedelta(seconds=5)).isoformat(),
                completed_at=(NOW - timedelta(seconds=4)).isoformat(),
            )
        )
        previous = attempt_id
        order += 1
    attempts.append(
        _session_attempt(
            attempt_id="d",
            bootstrap=False,
            previous_attempt_id=previous,
            causal_order=order,
            stdout_turn="d",
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        )
    )
    attempts.append(
        _session_attempt(
            attempt_id="e",
            bootstrap=False,
            previous_attempt_id="d",
            causal_order=order + 1,
            stdout_turn="e",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW + timedelta(seconds=3)).isoformat(),
            completed_at=(NOW + timedelta(seconds=5)).isoformat(),
        )
    )
    recover_codex_attempts(attempts)
    disputed = next(item for item in attempts if item.attempt_id == "d")
    successor = attempts[-1]
    assert disputed.recovered is False
    assert disputed.diagnostic in {
        "codex_counter_discontinuity",
        "codex_rollout_attribution_gap",
    }
    if disputed.rollout is not None:
        amount = difference(disputed.rollout.end, disputed.rollout.base)
        assert amount.input_tokens not in {30, 40, 80}
    assert successor.endpoint == _native(210)
    if successor.rollout is not None and successor.already_proven:
        assert successor.rollout.end == _native(210)


@pytest.mark.parametrize(
    ("steps", "keep_suffix"),
    [
        ([(150, None), (160, None)], False),
        ([(150, 10), (180, 10), (190, 10)], True),
    ],
    ids=["G2-close-160", "G2-suffix-190"],
)
def test_g2_close_below_floor_is_not_reusable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[int, int | None]],
    keep_suffix: bool,
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=12), last=100))
    write(path, task("b", 170, at=NOW - timedelta(seconds=8), last=70))
    records = task("c", None, at=NOW - timedelta(seconds=4))
    notices = [
        _token_count(
            usage(total),
            NOW - timedelta(seconds=4),
            last=None if last is None else usage(last),
        )
        for total, last in steps
    ]
    write(path, [*records[:-1], *notices, records[-1]])
    write(path, task("d", 210, at=NOW, last=40))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(100),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=13)).isoformat(),
            completed_at=(NOW - timedelta(seconds=11)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            endpoint=_native(170),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            launch_at=(NOW - timedelta(seconds=5)).isoformat(),
            completed_at=(NOW - timedelta(seconds=3)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a4",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            stdout_turn="d",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[2]
    if keep_suffix:
        assert failed.rollout is not None
        assert difference(failed.rollout.end, failed.rollout.base).input_tokens == 10
    else:
        assert failed.recovered is False
        assert failed.diagnostic in {
            "codex_counter_discontinuity",
            "codex_rollout_attribution_gap",
        }


def test_g3_repeated_event_does_not_double_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    stamp = NOW - timedelta(seconds=4)
    records = task("b", None, at=stamp)
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(140), stamp, last=usage(40)),
            _token_count(usage(140), stamp, last=usage(40)),
            records[-1],
        ],
    )
    write(path, task("c", 210, at=NOW, last=70))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    ends = [item.end.input_tokens for item in frozen.tasks if item.end is not None]
    assert ends == [100, 140, 210]
    assert frozen.tasks[1].count == 1


def _empty_last_with_total() -> dict[str, int]:
    return {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
        "total_tokens": 23083,
    }


@pytest.mark.parametrize("position", ["start", "middle", "end"])
def test_empty_last_repeat_preserves_turn_and_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, position: str
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path, 50000)
    notices = [(usage(50100), usage(100)), (usage(50130), usage(30))]
    index = {"start": 0, "middle": 1, "end": 2}[position]
    point = [50000, 50100, 50130][index]
    notices[index:index] = [(usage(point), _empty_last_with_total())] * 2
    _write_notices(path, "b", notices)
    captured = _capture(invocation, start, "b")
    write(path, task("c", 50150, at=NOW + timedelta(seconds=2), last=20))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic is None
    assert [item.turn_key for item in frozen.tasks] == [session_key(t) for t in "abc"]
    _, turn, successor = frozen.tasks
    assert turn.count == 2
    assert turn.last_local == _native(30)
    assert turn.checkpoints == (_native(50100), _native(50130))
    assert successor.base == _native(50130)
    assert successor.end == _native(50150)
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.complete and interval.count == 2
    assert difference(interval.end, interval.base).total_tokens == 130


@pytest.mark.parametrize(
    ("point", "override"),
    [
        (50101, {}),
        (50099, {}),
        (50100, {"input_tokens": 1}),
        (50100, {"cached_input_tokens": 1}),
        (50100, {"output_tokens": False}),
        (50100, {"total_tokens": -1}),
        (50100, {"total_tokens": True}),
    ],
)
def test_empty_last_repeat_still_rejects_invalid_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: int, override: dict[str, int]
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path, 50000)
    _write_notices(
        path,
        "b",
        [(usage(50100), usage(100)), (usage(point), _empty_last_with_total() | override)],
    )
    captured = _capture(invocation, start, "b")
    assert captured.get("usage_rollout_error") == "codex_rollout_attribution_gap"
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"
    assert [item.turn_key for item in frozen.tasks] == [session_key("a")]


def test_empty_last_repeat_cannot_hide_changed_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path, 50000)
    _write_notices(
        path,
        "b",
        [
            (_cache_usage(50100, 20), usage(100)),
            (_cache_usage(50100, 21), _empty_last_with_total()),
        ],
    )
    assert _capture(invocation, start, "b").get("usage_rollout_error") == (
        "codex_rollout_attribution_gap"
    )
    assert codex_rollout.freeze_authenticated_rollout(SID).diagnostic == (
        "codex_rollout_attribution_gap"
    )


def test_empty_last_repeat_needs_a_prior_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    _write_notices(path, "a", [(usage(50000), _empty_last_with_total())])
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic == "codex_rollout_attribution_gap"
    assert not frozen.tasks


def test_empty_last_repeat_alone_is_not_a_measured_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path, 50000)
    _write_notices(path, "b", [(usage(50000), _empty_last_with_total())])
    assert "usage_rollout" not in _capture(invocation, start, "b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic is None
    assert frozen.tasks[1].count == 0
    assert frozen.tasks[1].last_local is None


def test_s1_foreign_span_keeps_local_twenty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=10), last=100))
    write(path, task("foreign", 130, at=NOW - timedelta(seconds=7), last=30, model="unrelated"))
    records = task("b", None, at=NOW - timedelta(seconds=4))
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(140), NOW - timedelta(seconds=4), last=usage(10)),
            _token_count(usage(150), NOW - timedelta(seconds=4), last=usage(10)),
            records[-1],
        ],
    )
    write(path, task("c", 210, at=NOW, last=60))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(100),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=11)).isoformat(),
            completed_at=(NOW - timedelta(seconds=9)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            failed=True,
            launch_at=(NOW - timedelta(seconds=5)).isoformat(),
            completed_at=(NOW - timedelta(seconds=3)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[1]
    assert failed.rollout is not None
    assert difference(failed.rollout.end, failed.rollout.base).input_tokens == 20
    assert attempts[2].endpoint == _native(210)


@pytest.mark.parametrize(
    ("inputs", "outputs", "cached", "writes", "reasoning", "valid"),
    [
        (10, 0, 6, 4, None, True),
        (10, 0, 6, 5, None, False),
        (0, 4, None, None, 4, True),
        (0, 4, None, None, 5, False),
    ],
    ids=["cache-fit", "cache-overflow", "reason-fit", "reason-overflow"],
)
def test_i05_category_complements(
    inputs: int,
    outputs: int,
    cached: int | None,
    writes: int | None,
    reasoning: int | None,
    valid: bool,
) -> None:
    payload = {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": writes,
        "reasoning_output_tokens": reasoning,
    }
    native = ProviderNativeUsage.model_validate({k: v for k, v in payload.items() if v is not None})
    if valid:
        merge_snapshot(native, native)
    else:
        with pytest.raises(ValueError):
            merge_snapshot(native, native)


def test_i05_input_rollback_is_not_offset_by_output() -> None:
    previous = ProviderNativeUsage.model_validate(
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}
    )
    current = ProviderNativeUsage.model_validate(
        {"input_tokens": 9, "output_tokens": 7, "total_tokens": 16}
    )
    with pytest.raises(ValueError):
        difference(current, previous)


def test_i04_distinct_tasks_are_not_permutation_equivalent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=4), last=100))
    write(path, task("b", 140, at=NOW, last=40))
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert [item.turn_key for item in frozen.tasks] == [session_key("a"), session_key("b")]
    swapped_root = tmp_path / "swap"
    swapped_root.mkdir()
    path_swapped = local(swapped_root, monkeypatch)
    write(path_swapped, task("b", 140, at=NOW - timedelta(seconds=4), last=140))
    write(path_swapped, task("a", 100, at=NOW, last=100))
    swapped = codex_rollout.freeze_authenticated_rollout(SID)
    assert swapped.diagnostic == "codex_rollout_attribution_gap" or [
        item.end.input_tokens for item in swapped.tasks if item.end
    ] != [100, 140]


@pytest.mark.parametrize("field", ["session", "role", "model"])
def test_s2_identity_mismatch_does_not_mix_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=4), last=100))
    write(path, task("b", 140, at=NOW, last=40))
    first = _session_attempt(
        stdout_turn="a",
        endpoint=_native(100),
        already_proven=True,
        closed=True,
        launch_at=(NOW - timedelta(seconds=5)).isoformat(),
        completed_at=(NOW - timedelta(seconds=3)).isoformat(),
    )
    second_kwargs = dict(
        attempt_id="a2",
        bootstrap=False,
        previous_attempt_id="a1",
        causal_order=2,
        stdout_turn="b",
        launch_at=(NOW - timedelta(seconds=1)).isoformat(),
        completed_at=(NOW + timedelta(seconds=1)).isoformat(),
    )
    if field == "session":
        other = "019def00-0000-0000-0000-0000000000bb"
        second_kwargs["session_id"] = other
        second_kwargs["session"] = session_key(other)
    elif field == "role":
        second_kwargs["role"] = "reviewer"
    else:
        second_kwargs["model"] = "unrelated"
    recover_codex_attempts([first, _session_attempt(**second_kwargs)])
    assert first.endpoint == _native(100)


def test_visit_cost_is_linear_in_notices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    _write_notices(path, "b", [(usage(110), usage(10))] * 12)
    visits = {"n": 0}
    original = codex_rollout._usage

    def counted(raw):
        visits["n"] += 1
        return original(raw)

    monkeypatch.setattr(codex_rollout, "_usage", counted)
    captured = _capture(invocation, start, "b")
    assert "usage_rollout" in captured
    assert visits["n"] <= 40


def test_g1_turn_amounts_raise_session_comparable_floor() -> None:
    state = ChainState()
    observe_chain_point(
        state,
        scope="turn",
        observations=("a" * 64,),
        value=_native(100),
        rollout_end=None,
        contribution=_native(100),
    )
    observe_chain_point(
        state,
        scope="turn",
        observations=("b" * 64,),
        value=_native(70),
        rollout_end=None,
        contribution=_native(70),
    )
    observe_chain_point(
        state,
        scope="unverified",
        observations=(),
        value=None,
        rollout_end=None,
        contribution=None,
    )
    assert state.floor == _native(170)
    assert state.crossing(_native(150))
    assert not state.crossing(_native(180))


def test_rollout_only_session_does_not_override_turn_stdout_scope() -> None:
    previous = bound(1, vector(70, 0), scope="turn")
    current = bound(2, vector(30, 0), scope="turn")
    genuine = bound(2, vector(180, 0), scope="session")
    assert not scopes_conflict(previous.scope, previous.observations, "session", ())
    assert not scopes_conflict(
        "session", (), current.scope, current.observations, previous_closed=True
    )
    assert scopes_conflict(
        "session", (), current.scope, current.observations, previous_closed=False
    )
    attributed = attribute(current, previous)
    assert attributed.contribution is not None
    assert attributed.contribution.native.input_tokens == 30
    assert attribute(genuine, previous).diagnostic == "codex_scope_changed"


def _rollout_prefix(size: int) -> RolloutPrefix:
    return RolloutPrefix(size=size, sha256=f"{size:064x}"[-64:])


def test_f29_stdout_cache_cannot_admit_larger_local_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    _write_notices(path, "b", [(usage(110), _cache_usage(10, 3))])
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=start,
        stop=NOW,
        turn="b",
        has_stdout=True,
        stdout_endpoint=_native(110, cached=2),
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_smaller_increment_revalidates_against_stdout_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *records[:-1],
            _token_count(
                _cache_usage(100, 20), NOW - timedelta(seconds=3), last=_cache_usage(100, 20)
            ),
            records[-1],
        ],
    )
    invocation = {"session_id": SID, "model": "gpt-5.5"}
    raw = path.read_bytes()
    prior = RolloutPrefix(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    invocation["usage_prefix"] = prior.model_dump()
    invocation["usage_window_start"] = (NOW - timedelta(seconds=1)).isoformat()
    _write_notices(path, "b", [(usage(180), _cache_usage(10, 3))])
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="b",
        has_stdout=True,
        stdout_endpoint=_native(180, cached=22),
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }


def test_f29_incompatible_base_is_not_stdout_conflict() -> None:
    base = ProviderNativeUsage(
        input_tokens=160, output_tokens=20, total_tokens=180, reasoning_output_tokens=4
    )
    end = _native(210)
    stdout = _native(210)
    last = ProviderNativeUsage(input_tokens=30, output_tokens=0, total_tokens=30)
    enriched = revalidate_enriched_point(end, stdout, base=base, last=last)
    assert enriched.total_tokens == 210
    with pytest.raises(AttributionGap):
        revalidate_enriched_point(
            _native(180, cached=22),
            _native(180, cached=22),
            base=_native(100, cached=20),
            last=_cache_usage_native(10, 3),
        )


def _cache_usage_native(total: int, cached: int) -> ProviderNativeUsage:
    return ProviderNativeUsage(
        input_tokens=total,
        output_tokens=0,
        total_tokens=total,
        cached_input_tokens=cached,
    )


def test_f29_conflicting_lasts_keep_cache_constraint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, start = _anchor_after_prior(path)
    _write_notices(
        path,
        "b",
        [(usage(180), _cache_usage(10, 3)), (usage(180), usage(50))],
    )
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=start,
        stop=NOW,
        turn="b",
        has_stdout=True,
        stdout_endpoint=_native(180, cached=2),
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }


def _f30_selected_rows(tmp_path: Path, order: tuple[int, ...]):
    from ai_dev_loop.scheduler.domain.codex_usage import RolloutInterval
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    prefix = _rollout_prefix
    items = {
        1: bound(1, vector(100, 0)),
        2: bound(2, vector(170, 0)),
        3: bound(3, None, closed=False, observations=(), source_digest=None, ordinal=0),
        4: bound(4, None, closed=False, observations=(), source_digest=None, ordinal=0),
        5: bound(
            5,
            vector(180, 0),
            launch_digest="1" * 64,
            closed=True,
            rollout=RolloutInterval(
                session_key="b" * 64,
                turn_key="c" * 64,
                prefix=prefix(20),
                prior=prefix(10),
                start="2026-12-23T12:00:00+00:00",
                stop="2026-12-23T12:00:01+00:00",
                count=2,
                first_local=vector(150, 0),
                base=vector(150, 0),
                end=vector(180, 0),
                complete=False,
                closed_after_gap=True,
            ),
        ),
    }
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        for index in order:
            publish(conn, items[index])
        rows = []
        for index in range(1, 6):
            selected_row = selected(conn, str(index))
            assert selected_row is not None
            revision = selected_row[1]
            rows.append(
                (
                    None
                    if revision.contribution is None
                    else revision.contribution.normalized.total_tokens,
                    revision.diagnostic,
                    revision.coverage,
                )
            )
        replay = selected(conn, "5")
        publish(conn, items[5])
        again = selected(conn, "5")
    assert rows[4][0] is None
    assert rows[4][1] == "codex_counter_discontinuity"
    assert replay == again
    return rows


@pytest.mark.parametrize("order", [(1, 2, 3, 4, 5), (1, 3, 4, 5, 2)], ids=["causal", "late"])
def test_f30_late_floor_propagates_across_unchanged_gaps(
    tmp_path: Path, order: tuple[int, ...]
) -> None:
    _f30_selected_rows(tmp_path, order)


def test_f30_late_and_causal_orders_select_identical_rows(tmp_path: Path) -> None:
    causal = tmp_path / "causal"
    late = tmp_path / "late"
    causal.mkdir()
    late.mkdir()
    left = _f30_selected_rows(causal, (1, 2, 3, 4, 5))
    right = _f30_selected_rows(late, (1, 3, 4, 5, 2))
    assert left == right


def test_f31_session_stdout_below_floor_does_not_credit_successor() -> None:
    first = bound(1, vector(100, 0))
    second = bound(2, vector(170, 0))
    gap = bound(3, None, closed=False, observations=(), source_digest=None, ordinal=0)
    below = bound(4, vector(150, 0))
    successor = bound(5, vector(210, 0))
    amounts = []
    previous = None
    previous_revision = None
    floor = None
    from ai_dev_loop.scheduler.domain.codex_attribution import ChainState, observe_chain_point

    state = ChainState()
    for current in (first, second, gap, below, successor):
        revision = attribute(
            current,
            previous,
            previous_revision,
            floor=state.floor,
            complements=state.complements,
        )
        amounts.append(
            None if revision.contribution is None else revision.contribution.normalized.total_tokens
        )
        observe_chain_point(
            state,
            scope=current.scope,
            observations=current.observations,
            value=current.value,
            rollout_end=None,
            contribution=(
                revision.contribution.native if revision.contribution is not None else None
            ),
        )
        previous = current
        previous_revision = revision
        floor = state.floor
    del floor
    assert amounts == [100, 70, None, None, None]
    assert sum(item or 0 for item in amounts) == 170


def test_f31_sparse_cache_lower_bound_survives_unknown_snapshot() -> None:
    first = bound(1, vector(100, 0, 20))
    middle = bound(2, vector(120, 0))
    last = bound(3, vector(140, 0, 2))
    state = ChainState()
    first_revision = attribute(first, None)
    observe_chain_point(
        state,
        scope=first.scope,
        observations=first.observations,
        value=first.value,
        rollout_end=None,
        contribution=first_revision.contribution.native if first_revision.contribution else None,
    )
    middle_revision = attribute(
        middle, first, first_revision, floor=state.floor, complements=state.complements
    )
    assert middle_revision.contribution is not None
    observe_chain_point(
        state,
        scope=middle.scope,
        observations=middle.observations,
        value=middle.value,
        rollout_end=None,
        contribution=middle_revision.contribution.native,
    )
    rejected = attribute(
        last, middle, middle_revision, floor=state.floor, complements=state.complements
    )
    assert rejected.contribution is None
    assert rejected.diagnostic in {
        "codex_counter_discontinuity",
        "codex_rollout_attribution_gap",
        "codex_invalid_counters",
    }


@pytest.mark.parametrize("reverse", [False, True], ids=["ten-first", "fifty-first"])
def test_f32_rollback_notices_are_order_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=12), last=100))
    write(path, task("b", 170, at=NOW - timedelta(seconds=8), last=70))
    raw = path.read_bytes()
    prior = RolloutPrefix(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": prior.model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=5)).isoformat(),
    }
    notices = [(usage(150), usage(10)), (usage(150), usage(50)), (usage(180), usage(10))]
    if reverse:
        notices[0], notices[1] = notices[1], notices[0]
    records = task("d", None, at=NOW)
    write(
        path,
        [
            *records[:-1],
            *[_token_count(total, NOW, last=last) for total, last in notices],
            records[-1],
        ],
    )
    captured = _capture(invocation, NOW - timedelta(seconds=5), "d")
    assert (
        captured.get("usage_rollout_error")
        in {
            None,
            "codex_rollout_attribution_gap",
            "codex_counter_discontinuity",
        }
        or "usage_rollout" in captured
    )
    raw = path.read_bytes()
    invocation["usage_prefix"] = RolloutPrefix(
        size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
    ).model_dump()
    invocation["usage_window_start"] = (NOW + timedelta(seconds=1)).isoformat()
    write(path, task("e", 210, at=NOW + timedelta(seconds=2), last=30))
    successor = codex_rollout.capture(
        invocation,
        SID,
        start=NOW + timedelta(seconds=1),
        stop=NOW + timedelta(seconds=3),
        turn="e",
    )
    interval = RolloutInterval.model_validate(successor["usage_rollout"])
    assert interval.base.input_tokens == 180
    assert difference(interval.end, interval.base).input_tokens == 30


def test_f33_live_capture_keeps_independent_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=12), last=100))
    write(path, task("b", 170, at=NOW - timedelta(seconds=8), last=70))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=5)).isoformat(),
    }
    records = task("c", None, at=NOW - timedelta(seconds=4))
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(150), NOW - timedelta(seconds=4), last=usage(10)),
            _token_count(usage(180), NOW - timedelta(seconds=4), last=usage(10)),
            _token_count(usage(190), NOW - timedelta(seconds=4), last=usage(10)),
            records[-1],
        ],
    )
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=5),
        stop=NOW - timedelta(seconds=3),
        turn="c",
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 10
    assert interval.base.input_tokens == 180
    assert interval.end.input_tokens == 190


def test_f34_live_capture_keeps_local_suffix_after_foreign_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=12), last=100))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=5)).isoformat(),
    }
    stamp = (NOW - timedelta(seconds=4)).isoformat()
    write(
        path,
        [
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "foreign"},
            },
            {
                "timestamp": stamp,
                "type": "turn_context",
                "payload": {"type": "turn_context", "turn_id": "foreign", "model": "unrelated"},
            },
            _token_count(usage(130), NOW - timedelta(seconds=4)),
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "foreign"},
            },
        ],
    )
    records = task("c", None, at=NOW)
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(140), NOW, last=usage(10)),
            _token_count(usage(150), NOW, last=usage(10)),
            records[-1],
        ],
    )
    captured = codex_rollout.capture(
        invocation, SID, start=NOW - timedelta(seconds=5), stop=NOW, turn="c"
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 20
    assert interval.end.input_tokens == 150


def test_f35_chain_floor_visits_are_linear() -> None:
    from ai_dev_loop.scheduler.application.usage_recalculate import (
        _draft_chain_floor,
        _remember_draft_chain,
    )

    class Counting(dict):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.lookups = 0

        def get(self, key, default=None):
            self.lookups += 1
            return super().get(key, default)

    visits = []
    for size in (16, 32, 64):
        carried = Counting()
        items = []
        bounds = {}
        revisions = {}
        for index in range(1, size + 1):
            item = bound(index, vector(100 + index, 0) if index % 5 else None)
            if item.value is None:
                item = bound(
                    index, None, closed=False, observations=(), source_digest=None, ordinal=0
                )
            bounds[item.attempt_id] = item
            items.append(item)
        for item in items:
            draft = type(
                "Draft",
                (),
                {
                    "attempt_id": item.attempt_id,
                    "previous_attempt_id": item.previous_attempt_id,
                },
            )()
            _draft_chain_floor(draft, bounds, carried)
            revision = attribute(
                item, bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
            )
            revisions[item.attempt_id] = revision
            _remember_draft_chain(draft, item, revision, carried)
        visits.append(carried.lookups)
    assert visits[0] > 0
    assert visits[1] <= visits[0] * 3
    assert visits[2] <= visits[1] * 3
    assert visits[2] < 64 * 8


def test_f31_compatible_cache_growth_keeps_final_ten() -> None:
    first = bound(1, vector(100, 0, 20))
    middle = bound(2, vector(120, 0))
    last = bound(3, vector(130, 0, 40))
    state = ChainState()
    amounts = []
    previous = None
    previous_revision = None
    for current in (first, middle, last):
        revision = attribute(
            current,
            previous,
            previous_revision,
            floor=state.floor,
            complements=state.complements,
        )
        amounts.append(
            None if revision.contribution is None else revision.contribution.normalized.total_tokens
        )
        observe_chain_point(
            state,
            scope=current.scope,
            observations=current.observations,
            value=current.value,
            rollout_end=None,
            contribution=(
                revision.contribution.native if revision.contribution is not None else None
            ),
        )
        previous = current
        previous_revision = revision
    assert amounts == [100, 20, 10]


def test_f38_scope_exclusion_cannot_authorize_fallback_successor(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    first = bound(1, vector(100, 0), scope="turn")
    second = bound(2, vector(140, 0), scope="session")
    third = bound(3, vector(210, 0), scope="session", fallback_base=vector(180, 0))
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        publish(conn, first)
        publish(conn, second)
        publish(conn, third)
        rows = [selected(conn, str(index)) for index in (1, 2, 3)]
    assert rows[1] is not None and rows[1][1].diagnostic == "codex_scope_changed"
    successor = rows[2]
    assert successor is not None
    amount = (
        None
        if successor[1].contribution is None
        else successor[1].contribution.normalized.total_tokens
    )
    assert amount != 70


def test_f38_session_mismatch_cannot_authorize_later_delta(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    first = bound(1, vector(100, 0))
    mismatched = bound(2, vector(140, 0), session_key="f" * 64)
    later = bound(3, vector(210, 0))
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        publish(conn, first)
        publish(conn, mismatched)
        publish(conn, later)
        second = selected(conn, "2")
        third = selected(conn, "3")
    assert second is not None and second[1].diagnostic == "codex_session_mismatch"
    assert third is not None
    amount = (
        None if third[1].contribution is None else third[1].contribution.normalized.total_tokens
    )
    assert amount != 70


def _sqlite_chain(size: int, tmp_path: Path):
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    items = [bound(index, vector(100 + index, 0)) for index in range(1, size + 1)]
    return store, items, publish, selected


def test_f35_sqlite_late_publish_successor_queries_are_linear(tmp_path: Path) -> None:
    counts = []
    for size in (16, 32, 64):
        root = tmp_path / str(size)
        root.mkdir()
        store, items, publish, selected = _sqlite_chain(size, root)
        with store.begin_immediate() as conn:
            for item in items[1:]:
                publish(conn, item)
            queries = {"n": 0}

            def traced(sql: str, *, _queries=queries) -> None:
                if "previous_attempt_id" in sql:
                    _queries["n"] += 1

            conn.set_trace_callback(traced)
            publish(conn, items[0])
            conn.set_trace_callback(None)
            counts.append(queries["n"])
            replay = selected(conn, str(size))
            publish(conn, items[0])
            assert selected(conn, str(size)) == replay
    assert counts[0] > 0
    assert counts[1] <= counts[0] * 3
    assert counts[2] <= counts[1] * 3
    assert counts[2] < 64 * 8


def test_f35_sqlite_long_chain_does_not_recurse(tmp_path: Path) -> None:
    store, items, publish, selected = _sqlite_chain(1024, tmp_path)
    with store.begin_immediate() as conn:
        for item in items:
            publish(conn, item)
        last = selected(conn, "1024")
    assert last is not None
    assert last[1].contribution is not None
    assert last[1].contribution.normalized.total_tokens == 1


def _revision_selects(conn, action) -> int:
    queries = {"n": 0}

    def traced(sql: str) -> None:
        if "a.revision_id" in sql and "SELECT" in sql:
            queries["n"] += 1

    conn.set_trace_callback(traced)
    action()
    conn.set_trace_callback(None)
    return queries["n"]


def test_f35_sqlite_causal_publication_revision_reads_are_linear(tmp_path: Path) -> None:
    causal = []
    initial = []
    for size in (16, 32, 64):
        root = tmp_path / f"causal-{size}"
        root.mkdir()
        store, items, publish, selected = _sqlite_chain(size, root)
        with store.begin_immediate() as conn:
            causal.append(
                _revision_selects(
                    conn,
                    lambda publish=publish, items=items, conn=conn: [
                        publish(conn, item) for item in items
                    ],
                )
            )
            replay = selected(conn, str(size))
            publish(conn, items[-1])
            assert selected(conn, str(size)) == replay
        root = tmp_path / f"prefix-{size}"
        root.mkdir()
        store, items, publish, selected = _sqlite_chain(size, root)
        with store.begin_immediate() as conn:
            initial.append(
                _revision_selects(
                    conn,
                    lambda publish=publish, items=items, conn=conn: [
                        publish(conn, item) for item in items[1:]
                    ],
                )
            )
    assert causal[0] > 0
    assert causal[1] <= causal[0] * 3
    assert causal[2] <= causal[1] * 3
    assert causal[2] < 64 * 12
    assert initial[1] <= initial[0] * 3
    assert initial[2] <= initial[1] * 3
    assert initial[2] < 64 * 12


def _cache_write_usage(total: int, written: int) -> dict[str, int]:
    return {
        "input_tokens": total,
        "output_tokens": 0,
        "total_tokens": total,
        "cache_write_input_tokens": written,
    }


def _reason_usage(inputs: int, outputs: int, reasoning: int) -> dict[str, int]:
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "reasoning_output_tokens": reasoning,
    }


def _native_usage(**fields: int) -> ProviderNativeUsage:
    payload = {
        "input_tokens": fields.get("input_tokens", fields.get("total", 0)),
        "output_tokens": fields.get("output_tokens", 0),
        "total_tokens": fields.get(
            "total_tokens",
            fields.get("input_tokens", fields.get("total", 0)) + fields.get("output_tokens", 0),
        ),
    }
    for name in (
        "cached_input_tokens",
        "cache_write_input_tokens",
        "reasoning_output_tokens",
    ):
        if name in fields:
            payload[name] = fields[name]
    return ProviderNativeUsage.model_validate(payload)


def _capture_after_prior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior: dict[str, int],
    notices: list[tuple[dict, dict | None]],
    stdout: ProviderNativeUsage | None = None,
):
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *records[:-1],
            _token_count(prior, NOW - timedelta(seconds=3), last=prior),
            records[-1],
        ],
    )
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "b", notices)
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="b",
        has_stdout=stdout is not None,
        stdout_endpoint=stdout,
    )
    return captured, path


@pytest.mark.parametrize(
    ("notices", "stdout"),
    [
        (
            [(usage(130), _cache_usage(10, 3)), (usage(150), _cache_usage(10, 3))],
            _native(150, cached=24),
        ),
        (
            [(usage(130), _cache_usage(10, 3)), (usage(150), usage(10))],
            _native(150, cached=22),
        ),
    ],
    ids=["two-disjoint-reads", "one-read-against-stdout"],
)
def test_f29_span_constraints_reject_impossible_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[tuple[dict, dict | None]],
    stdout: ProviderNativeUsage,
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path, monkeypatch, _cache_usage(100, 20), notices, stdout
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_compatible_later_cache_span_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        _cache_usage(100, 20),
        [(_cache_usage(140, 30), _cache_usage(10, 3)), (usage(150), usage(10))],
        _native(150, cached=31),
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 50


@pytest.mark.parametrize("kind", ["write", "reasoning"])
def test_f29_write_and_reasoning_enrichment_rejects_local_three(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind == "write":
        prior = _cache_write_usage(100, 20)
        notices = [(usage(180), _cache_write_usage(10, 3))]
        stdout = _native_usage(input_tokens=180, cache_write_input_tokens=22)
    else:
        prior = _reason_usage(100, 10, 20)
        notices = [(_reason_usage(180, 20, 0), _reason_usage(10, 10, 3))]
        stdout = _native_usage(input_tokens=180, output_tokens=20, reasoning_output_tokens=22)
    captured, path = _capture_after_prior(tmp_path, monkeypatch, prior, notices, stdout)
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    rejected = captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    } or frozen.diagnostic in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert rejected
    del path


def test_f31_complement_bound_rejects_impossible_cache_growth() -> None:
    first = bound(1, vector(100, 0, 20))
    middle = bound(2, vector(120, 0))
    last = bound(3, vector(130, 0, 60))
    state = ChainState()
    amounts = []
    previous = None
    previous_revision = None
    for current in (first, middle, last):
        revision = attribute(
            current,
            previous,
            previous_revision,
            floor=state.floor,
            complements=state.complements,
        )
        amounts.append(
            None if revision.contribution is None else revision.contribution.normalized.total_tokens
        )
        observe_chain_point(
            state,
            scope=current.scope,
            observations=current.observations,
            value=current.value,
            rollout_end=None,
            contribution=(
                revision.contribution.native if revision.contribution is not None else None
            ),
        )
        previous = current
        previous_revision = revision
    assert amounts == [100, 20, None]


@pytest.mark.parametrize("reverse", [False, True], ids=["twenty-two-first", "twenty-three-first"])
@pytest.mark.parametrize("duplicate", [False, True], ids=["once", "duplicate"])
def test_f41_same_point_category_conflict_is_order_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool, duplicate: bool
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3), last=100))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    notices = [(_cache_usage(180, 22), usage(10)), (_cache_usage(180, 23), usage(10))]
    if reverse:
        notices.reverse()
    if duplicate:
        notices = [notices[0], notices[0], notices[1], notices[1]]
    records = task("b", None, at=NOW)
    write(
        path,
        [
            *records[:-1],
            *[_token_count(total, NOW, last=last) for total, last in notices],
            _token_count(_cache_usage(190, 24), NOW, last=usage(10)),
            _token_count(_cache_usage(200, 25), NOW, last=usage(10)),
            records[-1],
        ],
    )
    captured = _capture(invocation, NOW - timedelta(seconds=1), "b")
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert captured.get("usage_rollout_error") == "codex_rollout_attribution_gap"
    assert "usage_rollout" not in captured
    assert frozen.diagnostic == "codex_rollout_attribution_gap"


@pytest.mark.parametrize("reverse", [False, True], ids=["ten-first", "fifty-first"])
def test_f07_omitted_total_same_point_keeps_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reverse: bool
) -> None:
    path = local(tmp_path, monkeypatch)
    invocation, _start = _anchor_after_prior(path)
    first = usage(180)
    second = usage(180)
    second.pop("total_tokens")
    notices = [(first, usage(10)), (second, usage(50))]
    if reverse:
        notices.reverse()
    _write_notices(path, "b", notices)
    frozen = codex_rollout.freeze_authenticated_rollout(SID)
    assert frozen.diagnostic is None
    failed = next(
        item for item in frozen.tasks if item.end is not None and item.end.input_tokens == 180
    )
    assert failed.first_last_conflict is True
    raw = path.read_bytes()
    invocation["usage_prefix"] = RolloutPrefix(
        size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
    ).model_dump()
    invocation["usage_window_start"] = (NOW + timedelta(seconds=1)).isoformat()
    write(path, task("c", 210, at=NOW + timedelta(seconds=2), last=30))
    successor = codex_rollout.capture(
        invocation,
        SID,
        start=NOW + timedelta(seconds=1),
        stop=NOW + timedelta(seconds=3),
        turn="c",
    )
    interval = RolloutInterval.model_validate(successor["usage_rollout"])
    assert interval.base.input_tokens == 180
    assert difference(interval.end, interval.base).input_tokens == 30


def _f30_items():
    from ai_dev_loop.scheduler.domain.codex_usage import RolloutInterval

    prefix = _rollout_prefix
    return {
        1: bound(1, vector(100, 0)),
        2: bound(2, vector(170, 0)),
        3: bound(3, None, closed=False, observations=(), source_digest=None, ordinal=0),
        4: bound(4, None, closed=False, observations=(), source_digest=None, ordinal=0),
        5: bound(
            5,
            vector(180, 0),
            launch_digest="1" * 64,
            closed=True,
            rollout=RolloutInterval(
                session_key="b" * 64,
                turn_key="c" * 64,
                prefix=prefix(20),
                prior=prefix(10),
                start="2026-12-23T12:00:00+00:00",
                stop="2026-12-23T12:00:01+00:00",
                count=2,
                first_local=vector(150, 0),
                base=vector(150, 0),
                end=vector(180, 0),
                complete=False,
                closed_after_gap=True,
            ),
        ),
    }


def _selected_amount(selected_row):
    if selected_row is None or selected_row[1].contribution is None:
        return None
    return selected_row[1].contribution.normalized.total_tokens


def test_f30_separate_transactions_keep_late_floor(tmp_path: Path) -> None:
    import gc

    from ai_dev_loop.scheduler.infrastructure.codex_usage import (
        _state_after,
        publish,
        selected,
        state_after,
    )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    items = _f30_items()
    for trial in range(12):
        root = tmp_path / f"reuse-{trial}"
        root.mkdir()
        store = SqliteSchedulerStore(root / "engine.sqlite3")
        with store.begin_immediate() as conn:
            for index in (1, 3, 4):
                publish(conn, items[index])
        gc.collect()
        with store.begin_immediate() as conn:
            publish(conn, items[2])
            reconstructed = _state_after(conn, "4", {})
            carried = state_after(conn, "4")
            assert reconstructed.floor is not None
            assert reconstructed.floor.input_tokens == 170
            assert carried.floor == reconstructed.floor
        gc.collect()
        with store.begin_immediate() as conn:
            reconstructed = _state_after(conn, "4", {})
            carried = state_after(conn, "4")
            assert reconstructed.floor is not None
            assert reconstructed.floor.input_tokens == 170
            assert carried.floor == reconstructed.floor
            publish(conn, items[5])
            fifth = selected(conn, "5")
        assert _selected_amount(fifth) is None
        assert fifth is not None
        assert fifth[1].diagnostic == "codex_counter_discontinuity"


def test_f30_savepoint_rollback_discards_cached_floor(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import (
        _state_after,
        publish,
        selected,
        state_after,
    )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    items = _f30_items()
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        for index in (1, 3, 4):
            publish(conn, items[index])
        before = _state_after(conn, "4", {})
        conn.execute("SAVEPOINT f30_late")
        publish(conn, items[2])
        during = state_after(conn, "4")
        assert during.floor is not None
        assert during.floor.input_tokens == 170
        conn.execute("ROLLBACK TO SAVEPOINT f30_late")
        reconstructed = _state_after(conn, "4", {})
        carried = state_after(conn, "4")
        assert selected(conn, "2") is None
        assert reconstructed.floor == before.floor
        assert carried.floor == reconstructed.floor
        if reconstructed.floor is not None:
            assert reconstructed.floor.input_tokens != 170


def test_f35_per_transaction_causal_publication_is_linear(tmp_path: Path) -> None:
    causal = []
    held: list[object] = []
    for size in (16, 32, 64):
        root = tmp_path / f"tx-{size}"
        root.mkdir()
        store, items, publish, selected = _sqlite_chain(size, root)
        queries = {"n": 0}

        def traced(sql: str, *, _queries=queries) -> None:
            if "a.revision_id" in sql and "SELECT" in sql:
                _queries["n"] += 1

        for item in items:
            with store.begin_immediate() as conn:
                held.append(conn)
                conn.set_trace_callback(traced)
                publish(conn, item)
                conn.set_trace_callback(None)
        with store.begin_read() as conn:
            held.append(conn)
            replay = selected(conn, str(size))
        with store.begin_immediate() as conn:
            held.append(conn)
            publish(conn, items[-1])
            assert selected(conn, str(size)) == replay
        causal.append(queries["n"])
    assert causal[0] > 0
    assert causal[1] <= causal[0] * 3
    assert causal[2] <= causal[1] * 3
    assert causal[2] < 64 * 12
    del held


@pytest.mark.parametrize(
    ("notices", "stdout", "accepted"),
    [
        (
            [
                (usage(120), _cache_usage(10, 3)),
                (_cache_usage(130, 22), usage(10)),
                (usage(150), usage(10)),
            ],
            _native(150, cached=24),
            False,
        ),
        (
            [
                (_cache_usage(120, 23), usage(10)),
                (usage(130), _cache_usage(10, 3)),
                (usage(150), usage(10)),
            ],
            _native(150, cached=24),
            False,
        ),
        (
            [
                (_cache_usage(120, 23), usage(10)),
                (usage(130), _cache_usage(10, 3)),
                (usage(150), usage(10)),
            ],
            _native(150, cached=26),
            True,
        ),
    ],
    ids=["three-reads-by-120", "one-read-after-120", "compatible-twenty-six"],
)
def test_f29_intermediate_frontiers_keep_span_constraints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[tuple[dict, dict | None]],
    stdout: ProviderNativeUsage,
    accepted: bool,
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path, monkeypatch, _cache_usage(100, 20), notices, stdout
    )
    if accepted:
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert difference(interval.end, interval.base).input_tokens == 50
        return
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_rollout_only_revalidates_without_failure_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        _cache_usage(100, 20),
        [(usage(130), _cache_usage(10, 3)), (_cache_usage(150, 24), _cache_usage(10, 3))],
        None,
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_rollout_only_recovery_rejects_without_failure_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=6))
    write(
        path,
        [
            *records[:-1],
            _token_count(
                _cache_usage(100, 20), NOW - timedelta(seconds=6), last=_cache_usage(100, 20)
            ),
            records[-1],
        ],
    )
    _write_notices(
        path,
        "b",
        [(usage(130), _cache_usage(10, 3)), (_cache_usage(150, 24), _cache_usage(10, 3))],
        at=NOW - timedelta(seconds=3),
    )
    write(path, task("c", 210, at=NOW, last=60))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(100, cached=20),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[1]
    assert failed.rollout is None
    assert failed.diagnostic in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
        "codex_counter_discontinuity",
    }


def test_f29_predecessor_stdout_category_rejects_first_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=3), last=100))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(
        path,
        "b",
        [(_cache_usage(130, 22), _cache_usage(10, 3)), (usage(150), usage(10))],
    )
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="b",
        has_stdout=True,
        stdout_endpoint=_native(150, cached=24),
        origin=_native(100, cached=20),
        floor=_native(100, cached=20),
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }


def _joint_usage(inputs: int, *, cached: int | None = None, written: int | None = None):
    payload = {
        "input_tokens": inputs,
        "output_tokens": 0,
        "total_tokens": inputs,
    }
    if cached is not None:
        payload["cached_input_tokens"] = cached
    if written is not None:
        payload["cache_write_input_tokens"] = written
    return ProviderNativeUsage.model_validate(payload)


def _chain_amounts(points: list[ProviderNativeUsage]) -> list[int | None]:
    state = ChainState()
    amounts: list[int | None] = []
    previous = None
    previous_revision = None
    for index, value in enumerate(points, 1):
        current = bound(index, value)
        revision = attribute(
            current,
            previous,
            previous_revision,
            floor=state.floor,
            complements=state.complements,
        )
        amounts.append(
            None if revision.contribution is None else revision.contribution.normalized.total_tokens
        )
        observe_chain_point(
            state,
            scope=current.scope,
            observations=current.observations,
            value=current.value,
            rollout_end=None,
            contribution=(
                revision.contribution.native if revision.contribution is not None else None
            ),
        )
        previous = current
        previous_revision = revision
    return amounts


@pytest.mark.parametrize("reverse", [False, True], ids=["reads-then-writes", "writes-then-reads"])
def test_f31_joint_cache_feasibility_rejects_retained_bounds(reverse: bool) -> None:
    first = _joint_usage(100, cached=None if reverse else 90, written=90 if reverse else None)
    last = _joint_usage(130, cached=50 if reverse else None, written=None if reverse else 50)
    amounts = _chain_amounts([first, _joint_usage(120), last])
    assert amounts == [100, 20, None]


def test_f31_joint_exact_fit_keeps_final_ten() -> None:
    amounts = _chain_amounts(
        [_joint_usage(100, cached=90), _joint_usage(120), _joint_usage(130, written=40)]
    )
    assert amounts == [100, 20, 10]


def test_f42_complete_predecessor_close_credits_reconstructed_forty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(170), usage(30)), (usage(180), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(140))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
        stdout_close=origin,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.base.input_tokens == 140
    assert difference(interval.end, interval.base).input_tokens == 40


def test_f42_incompatible_first_last_keeps_partial_ten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(170), usage(50)), (usage(180), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(140))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
        stdout_close=origin,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 10


def test_f42_single_checkpoint_uses_complete_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(160), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(120))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
        stdout_close=origin,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.base.input_tokens == 120
    assert difference(interval.end, interval.base).input_tokens == 40


def test_f42_floor_alone_is_not_a_complete_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(170), usage(30)), (usage(180), usage(10))])
    floor = ProviderNativeUsage.model_validate(usage(140))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=floor,
        origin=None,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 10


def test_f29_non_default_ledger_supplies_published_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_dev_loop.scheduler.application import token_usage_capture
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    db_path = tmp_path / "custom-ledger.sqlite3"
    store = SqliteSchedulerStore(db_path)
    _insert_usage_attempts(db_path, ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(100, 0, 20)))
        publish(conn, bound(2, vector(180, 0)))
    artifact_root = tmp_path / "artifacts"
    run_root = artifact_root / "runs" / ("a" * 64)
    run_root.mkdir(parents=True)
    seen: dict[str, str] = {}
    original = token_usage_capture.floor_before_attempt

    def wrapped(conn, attempt_id: str):
        row = conn.execute("PRAGMA database_list").fetchone()
        seen["path"] = str(row[2])
        return original(conn, attempt_id)

    monkeypatch.setattr(token_usage_capture, "floor_before_attempt", wrapped)
    token_usage_capture._published_floor(run_root, "2", db_path=db_path)
    assert seen.get("path") == str(db_path.resolve())


def test_f29_frozen_match_distinguishes_unavailable_from_contradiction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_dev_loop.scheduler.application import codex_usage
    from ai_dev_loop.scheduler.domain.codex_usage import RolloutInterval, RolloutPrefix

    stored_interval = RolloutInterval(
        session_key="b" * 64,
        turn_key="c" * 64,
        prefix=_rollout_prefix(20),
        prior=_rollout_prefix(10),
        start="2026-12-23T12:00:00+00:00",
        stop="2026-12-23T12:00:01+00:00",
        count=2,
        first_local=vector(180, 0),
        base=vector(180, 0),
        end=vector(190, 0),
        complete=False,
        closed_after_gap=True,
    )
    stored = stored_interval.model_dump(mode="json")
    cutoff = stored_interval.prefix
    assert isinstance(cutoff, RolloutPrefix)
    monkeypatch.setattr(codex_usage, "frozen_cutoff_status", lambda sid, prefix: "unavailable")
    unavailable = codex_usage._adopt_frozen_recapture(
        stored,
        {"usage_rollout_error": "codex_rollout_missing"},
        sid="session",
        cutoff=cutoff,
    )
    monkeypatch.setattr(codex_usage, "frozen_cutoff_status", lambda sid, prefix: "match")
    contradicted = codex_usage._adopt_frozen_recapture(
        stored,
        {"usage_rollout_error": "codex_rollout_conflict"},
        sid="session",
        cutoff=cutoff,
    )
    gap = codex_usage._adopt_frozen_recapture(
        stored,
        {"usage_rollout_error": "codex_rollout_attribution_gap"},
        sid="session",
        cutoff=cutoff,
    )
    assert unavailable == stored
    assert contradicted is None
    assert gap is None


def test_f34_materialize_recapture_requires_authenticated_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=12), last=100))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=5)).isoformat(),
    }
    stamp = (NOW - timedelta(seconds=4)).isoformat()
    write(
        path,
        [
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "foreign"},
            },
            {
                "timestamp": stamp,
                "type": "turn_context",
                "payload": {"type": "turn_context", "turn_id": "foreign", "model": "unrelated"},
            },
            _token_count(usage(130), NOW - timedelta(seconds=4)),
            {
                "timestamp": stamp,
                "type": "event_msg",
                "payload": {"type": "task_complete", "turn_id": "foreign"},
            },
        ],
    )
    records = task("c", None, at=NOW)
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(140), NOW, last=usage(10)),
            _token_count(usage(150), NOW, last=usage(10)),
            records[-1],
        ],
    )
    start = NOW - timedelta(seconds=5)
    captured = codex_rollout.capture(invocation, SID, start=start, stop=NOW, turn="c")
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 20
    recovered = codex_rollout.turn_id_for_key(SID, interval.prefix, interval.turn_key)
    assert recovered == "c"
    without_turn = codex_rollout.capture(
        invocation,
        SID,
        start=start,
        stop=NOW,
        has_stdout=False,
        cutoff=interval.prefix,
    )
    assert without_turn.get("usage_rollout_error") == "codex_rollout_attribution_gap"
    with_turn = codex_rollout.capture(
        invocation,
        SID,
        start=start,
        stop=NOW,
        turn=recovered,
        has_stdout=False,
        cutoff=interval.prefix,
    )
    kept = RolloutInterval.model_validate(with_turn["usage_rollout"])
    assert difference(kept.end, kept.base).input_tokens == 20


def test_f42_closed_turn_sum_is_a_complete_origin(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.domain.codex_attribution import reusable_close
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, state_after
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    first = bound(1, vector(100, 0), scope="session")
    second = bound(2, vector(40, 0), scope="turn")
    with store.begin_immediate() as conn:
        publish(conn, first)
        publish(conn, second)
        state = state_after(conn, "2")
        origin = reusable_close(
            scope=second.scope,
            closed=second.closed,
            rollout_end=None,
            value=second.value,
            state=state,
        )
        floor_only = reusable_close(
            scope=second.scope,
            closed=False,
            rollout_end=None,
            value=second.value,
            state=state,
        )
    assert origin is not None
    assert origin.input_tokens == 140
    assert floor_only is None
    assert state.floor is not None
    assert state.floor.input_tokens == 140


def test_f03_internal_rollback_is_gap_not_stdout_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=3))
    write(
        path,
        [
            *records[:-1],
            _token_count(usage(170), NOW - timedelta(seconds=3), last=usage(70)),
            records[-1],
        ],
    )
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
        "usage_closed_turn": session_key("a"),
        "usage_closed_value": usage(170),
    }
    _write_notices(path, "b", [(usage(150), usage(10)), (usage(180), usage(10))])
    origin = _native(170)
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="b",
        has_stdout=True,
        stdout_endpoint=origin.model_copy(update={"input_tokens": 180, "total_tokens": 180}),
        floor=origin,
        origin=origin,
    )
    assert captured.get("usage_rollout_error") != "codex_rollout_conflict"
    if "usage_rollout" in captured:
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert interval.closed_after_gap is True
        assert difference(interval.end, interval.base).input_tokens == 0
    else:
        assert captured.get("usage_rollout_error") in {
            "codex_rollout_attribution_gap",
            "codex_rollout_global_gap",
        }
    write(path, task("c", 210, at=NOW + timedelta(seconds=2), last=30))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(170),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            endpoint=_native(180),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW + timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=3)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[1]
    successor = attempts[2]
    assert failed.diagnostic != "codex_rollout_conflict"
    assert failed.rollout is None or failed.local_increment is None
    if successor.endpoint is not None and successor.endpoint.input_tokens == 210:
        amount = None
        if successor.rollout is not None:
            amount = difference(successor.rollout.end, successor.rollout.base).input_tokens
        elif successor.local_increment is not None:
            amount = successor.local_increment.input_tokens
        assert amount in {None, 30}


def _usage_dict(value: ProviderNativeUsage | dict) -> dict:
    if isinstance(value, ProviderNativeUsage):
        return value.model_dump(exclude_none=True)
    return value


def _capture_joint_after_prior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior: ProviderNativeUsage,
    notices: list[tuple[ProviderNativeUsage | dict, ProviderNativeUsage | dict | None]],
    stdout: ProviderNativeUsage | None = None,
):
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=3))
    prior_raw = _usage_dict(prior)
    write(
        path,
        [
            *records[:-1],
            _token_count(prior_raw, NOW - timedelta(seconds=3), last=prior_raw),
            records[-1],
        ],
    )
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(
        path,
        "b",
        [
            (_usage_dict(total), None if last is None else _usage_dict(last))
            for total, last in notices
        ],
    )
    return (
        codex_rollout.capture(
            invocation,
            SID,
            start=NOW - timedelta(seconds=1),
            stop=NOW,
            turn="b",
            has_stdout=stdout is not None,
            stdout_endpoint=stdout,
            floor=prior,
            origin=prior,
        ),
        path,
    )


def test_f30_rollback_then_late_publish_does_not_raise(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import (
        _PATH_CACHES,
        _state_after,
        publish,
        selected,
        state_after,
    )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    items = _f30_items()
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        publish(conn, items[1])
    try:
        with store.begin_immediate() as conn:
            publish(conn, items[3])
            raise RuntimeError("rollback-3")
    except RuntimeError:
        pass
    with store.begin_immediate() as conn:
        publish(conn, items[2])
        reconstructed = _state_after(conn, "2", {})
        carried = state_after(conn, "2")
        assert selected(conn, "2") is not None
        assert reconstructed.floor is not None
        assert reconstructed.floor.input_tokens == 170
        assert carried.floor == reconstructed.floor
    warmed = dict(_PATH_CACHES)
    with store.begin_read() as conn:
        independent = _state_after(conn, "2", {})
        assert independent.floor == reconstructed.floor
    assert _PATH_CACHES.keys() == warmed.keys()


def test_f30_savepoint_rollback_then_late_publish_does_not_raise(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import (
        _state_after,
        publish,
        selected,
        state_after,
    )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    items = _f30_items()
    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        publish(conn, items[1])
        conn.execute("SAVEPOINT f30_missing")
        publish(conn, items[3])
        conn.execute("ROLLBACK TO SAVEPOINT f30_missing")
        assert selected(conn, "3") is None
        publish(conn, items[2])
        reconstructed = _state_after(conn, "2", {})
        carried = state_after(conn, "2")
        assert reconstructed.floor is not None
        assert reconstructed.floor.input_tokens == 170
        assert carried.floor == reconstructed.floor
    with store.begin_immediate() as conn:
        publish(conn, items[2])
        assert selected(conn, "2") is not None


def test_f29_later_disjoint_reads_exceed_intermediate_frontier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        _cache_usage(100, 20),
        [
            (_cache_usage(120, 23), usage(10)),
            (usage(130), _cache_usage(10, 3)),
            (usage(140), _cache_usage(10, 3)),
            (usage(150), usage(10)),
        ],
        _native(150, cached=27),
    )
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_later_disjoint_reads_keep_compatible_twenty_nine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        _cache_usage(100, 20),
        [
            (_cache_usage(120, 23), usage(10)),
            (usage(130), _cache_usage(10, 3)),
            (usage(140), _cache_usage(10, 3)),
            (usage(150), usage(10)),
        ],
        _native(150, cached=29),
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 50


@pytest.mark.parametrize("kind", ["write", "reasoning", "complement"])
def test_f29_later_disjoint_category_frontiers_reject_impossible_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    if kind == "write":
        prior = _cache_write_usage(100, 20)
        notices = [
            (_cache_write_usage(120, 23), usage(10)),
            (usage(130), _cache_write_usage(10, 3)),
            (usage(140), _cache_write_usage(10, 3)),
            (usage(150), usage(10)),
        ]
        stdout = _native_usage(input_tokens=150, cache_write_input_tokens=27)
    elif kind == "reasoning":
        prior = _reason_usage(100, 10, 20)
        notices = [
            (_reason_usage(120, 10, 23), usage(10)),
            (_reason_usage(130, 10, 0), _reason_usage(10, 10, 3)),
            (_reason_usage(140, 10, 0), _reason_usage(10, 10, 3)),
            (_reason_usage(150, 10, 0), usage(10)),
        ]
        stdout = _native_usage(input_tokens=150, output_tokens=10, reasoning_output_tokens=27)
    else:
        prior = {
            "input_tokens": 100,
            "output_tokens": 0,
            "total_tokens": 100,
            "cached_input_tokens": 20,
            "cache_write_input_tokens": 10,
        }
        notices = [
            (
                {
                    "input_tokens": 120,
                    "output_tokens": 0,
                    "total_tokens": 120,
                    "cached_input_tokens": 23,
                    "cache_write_input_tokens": 10,
                },
                usage(10),
            ),
            (usage(130), _cache_usage(10, 3)),
            (usage(140), _cache_usage(10, 3)),
            (usage(150), usage(10)),
        ]
        stdout = _native_usage(
            input_tokens=150, cached_input_tokens=27, cache_write_input_tokens=10
        )
    captured, _path = _capture_after_prior(tmp_path, monkeypatch, prior, notices, stdout)
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f29_later_disjoint_recovery_rejects_unsupported_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    records = task("a", None, at=NOW - timedelta(seconds=6))
    write(
        path,
        [
            *records[:-1],
            _token_count(
                _cache_usage(100, 20), NOW - timedelta(seconds=6), last=_cache_usage(100, 20)
            ),
            records[-1],
        ],
    )
    _write_notices(
        path,
        "b",
        [
            (_cache_usage(120, 23), usage(10)),
            (usage(130), _cache_usage(10, 3)),
            (usage(140), _cache_usage(10, 3)),
            (usage(150), usage(10)),
        ],
        at=NOW - timedelta(seconds=3),
    )
    write(path, task("c", 210, at=NOW, last=60))
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=_native(100, cached=20),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=7)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            endpoint=_native(150, cached=27),
            launch_at=(NOW - timedelta(seconds=4)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=_native(210),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[1]
    amount = None
    if failed.rollout is not None:
        amount = difference(failed.rollout.end, failed.rollout.base).input_tokens
    assert amount != 50
    assert failed.diagnostic in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }


@pytest.mark.parametrize(
    ("written", "cached", "accepted"),
    [
        (40, None, False),
        (40, 92, False),
        (37, None, True),
    ],
    ids=["forty-writes-plus-local-reads", "ninety-two-reads", "compatible-thirty-seven"],
)
def test_f31_carried_reads_plus_local_increment_joint_fit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: int,
    cached: int | None,
    accepted: bool,
) -> None:
    prior = _joint_usage(100, cached=90)
    end = _joint_usage(130, cached=cached, written=written)
    captured, _path = _capture_joint_after_prior(
        tmp_path,
        monkeypatch,
        prior,
        [(_joint_usage(120), None), (end, _cache_usage(10, 3))],
        end,
    )
    if accepted:
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert difference(interval.end, interval.base).input_tokens == 30
        return
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f42_measured_zero_keeps_complete_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(130), usage(30)), (usage(140), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(100))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
        stdout_close=origin,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.base.input_tokens == 100
    assert difference(interval.end, interval.base).input_tokens == 40


def test_f42_one_token_turn_keeps_complete_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=4)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(131), usage(30)), (usage(141), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(101))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
        stdout_close=origin,
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.base.input_tokens == 101
    assert difference(interval.end, interval.base).input_tokens == 40


def test_f42_unmeasured_gap_does_not_reuse_complete_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=8), last=100))
    write(path, task("b", 100, at=NOW - timedelta(seconds=4), last=0))
    write(path, task("gap", None, at=NOW - timedelta(seconds=3)))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", [(usage(130), usage(30)), (usage(140), usage(10))])
    origin = ProviderNativeUsage.model_validate(usage(100))
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        floor=origin,
        origin=origin,
    )
    interval = captured.get("usage_rollout")
    if interval is None:
        assert captured.get("usage_rollout_error") in {
            "codex_rollout_attribution_gap",
            "codex_rollout_global_gap",
        }
        return
    parsed = RolloutInterval.model_validate(interval)
    assert parsed.base.input_tokens != 100
    assert difference(parsed.end, parsed.base).input_tokens != 40


def test_f45_rollback_does_not_test_earlier_span_against_later_frontier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        usage(100),
        [
            (usage(140), usage(40)),
            (usage(120), usage(10)),
            (usage(150), usage(10)),
            (usage(160), usage(10)),
        ],
        _native(160),
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert interval.base.input_tokens == 150
    assert difference(interval.end, interval.base).input_tokens == 10


def test_f45_last_ten_control_keeps_independent_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        usage(100),
        [(usage(n), usage(10)) for n in (140, 120, 150, 160)],
        _native(160),
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 10


def test_f43_originless_span_keeps_measured_cache_complements() -> None:
    end = ProviderNativeUsage.model_validate(_cache_usage(100, 10))
    minima = category_counts(end)
    revalidate_spans(
        [SpanConstraint(None, end, minima, end)],
        origin=None,
        endpoint=end,
    )


def test_f43_increasing_notices_use_linear_constraint_visits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_dev_loop.scheduler.domain import codex_attribution as attr

    visits = []
    for size in (8, 16, 32, 96):
        attr.reset_constraint_visits()
        notices = [
            (usage(100 + 10 * index), usage(1 if index == size else 10))
            for index in range(1, size + 1)
        ]
        root = tmp_path / f"n{size}"
        root.mkdir()
        captured, _path = _capture_after_prior(
            root,
            monkeypatch,
            usage(100),
            notices,
            _native(100 + 10 * size),
        )
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert difference(interval.end, interval.base).input_tokens == 10 * size
        visits.append(attr.constraint_visits())
    assert visits[0] > 0
    assert visits[1] <= visits[0] * 3
    assert visits[2] <= visits[1] * 3
    assert visits[3] <= visits[2] * 4
    assert visits[3] < 96 * 12


def test_f43_final_validation_honors_processing_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_dev_loop.scheduler.domain import codex_attribution as attr

    calls = {"n": 0}
    original = attr.revalidate_spans

    def budgeted(*args, **kwargs):
        calls["n"] += 1
        raise TimeoutError

    monkeypatch.setattr(codex_rollout, "revalidate_spans", budgeted)
    captured, _path = _capture_after_prior(
        tmp_path,
        monkeypatch,
        usage(100),
        [(usage(110), usage(10)), (usage(120), usage(1))],
        None,
    )
    assert calls["n"] >= 1
    assert captured.get("usage_rollout_error") == "codex_rollout_budget"
    del original


def _count_validation_rows(conn, action) -> int:
    from ai_dev_loop.scheduler.infrastructure import codex_usage as infra

    rows = {"n": 0}
    original_selected = infra.selected
    original_revision = infra._selected_revision_id

    def selected(current, attempt_id, *, _rows=rows):
        result = original_selected(current, attempt_id)
        if result is not None:
            _rows["n"] += 1
        return result

    def revision(current, attempt_id, *, _rows=rows):
        result = original_revision(current, attempt_id)
        if result is not None:
            _rows["n"] += 1
        return result

    scans = {"n": 0}

    def traced(sql: str) -> None:
        text = " ".join(sql.split())
        if "FROM scheduler_codex_usage_active" in text and "WHERE" not in text:
            scans["n"] += 1000
        if "FROM scheduler_codex_usage_boundaries" in text and "ORDER BY rowid" in text:
            scans["n"] += 1000

    infra.selected = selected
    infra._selected_revision_id = revision
    conn.set_trace_callback(traced)
    try:
        action()
    finally:
        infra.selected = original_selected
        infra._selected_revision_id = original_revision
        conn.set_trace_callback(None)
    return rows["n"] + scans["n"]


def test_f35_validation_rows_are_linear_across_transactions(tmp_path: Path) -> None:
    counted = []
    held: list[object] = []
    for size in (16, 32, 64):
        root = tmp_path / f"rows-{size}"
        root.mkdir()
        store, items, publish, selected = _sqlite_chain(size, root)
        total = {"n": 0}

        def publish_all(
            *,
            store=store,
            items=items,
            publish=publish,
            total=total,
            held=held,
        ) -> None:
            for item in items:
                with store.begin_immediate() as conn:
                    held.append(conn)
                    total["n"] += _count_validation_rows(
                        conn, lambda item=item, conn=conn: publish(conn, item)
                    )

        publish_all()
        counted.append(total["n"])
        with store.begin_read() as conn:
            held.append(conn)
            replay = selected(conn, str(size))
        with store.begin_immediate() as conn:
            held.append(conn)
            publish(conn, items[-1])
            assert selected(conn, str(size)) == replay
    assert counted[1] <= counted[0] * 3
    assert counted[2] <= counted[1] * 3
    assert counted[2] < 64 * 12
    del held


def test_f35_unrelated_history_does_not_multiply_validation(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    causal = [bound(index, vector(100 + index, 0)) for index in range(1, 17)]
    unrelated = [
        bound(
            index,
            vector(40 + index, 0),
            session_key="c" * 64,
            previous_attempt_id=str(index - 1) if index > 17 else None,
        )
        for index in range(17, 49)
    ]
    with store.begin_immediate() as conn:
        for item in unrelated:
            publish(conn, item)
    rows = {"n": 0}
    for item in causal:
        with store.begin_immediate() as conn:
            rows["n"] += _count_validation_rows(
                conn, lambda item=item, conn=conn: publish(conn, item)
            )
    assert rows["n"] < 16 * 12


def _insert_usage_attempts(db_path: Path, attempt_ids: tuple[str, ...]) -> None:
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        now = "2026-12-23T12:00:00+00:00"
        for index, attempt_id in enumerate(attempt_ids, 1):
            conn.execute(
                """
                INSERT INTO scheduler_attempts(
                    attempt_id, run_id, dispatch_id, component, iteration, status,
                    created_at, updated_at
                ) VALUES (?, 'run-f44', ?, 'codex_implementer', ?, 'completed', ?, ?)
                """,
                (attempt_id, f"dispatch-{attempt_id}", index, now, now),
            )
        conn.commit()
    finally:
        conn.close()


def test_f44_unrelated_and_linked_ledgers_do_not_supply_floors(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.application import token_usage_capture
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    unrelated = tmp_path / "backup.sqlite3"
    store = SqliteSchedulerStore(unrelated)
    _insert_usage_attempts(unrelated, ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(100, 0)))
        publish(conn, bound(2, vector(180, 0)))
    run_root = tmp_path / "artifacts" / "runs" / ("a" * 64)
    run_root.mkdir(parents=True)
    floor, origin, _stdout_close = token_usage_capture._published_floor(run_root, "2")
    assert floor is None
    assert origin is None

    outside = tmp_path / "outside" / "secret.sqlite3"
    outside.parent.mkdir()
    store = SqliteSchedulerStore(outside)
    _insert_usage_attempts(outside, ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(120, 0)))
        publish(conn, bound(2, vector(180, 0)))
    linked_root = tmp_path / "linked"
    linked_root.mkdir()
    (linked_root / "engine.sqlite3").symlink_to(outside)
    linked_run = linked_root / "artifacts" / "runs" / ("b" * 64)
    linked_run.mkdir(parents=True)
    floor, origin, _stdout_close = token_usage_capture._published_floor(linked_run, "2")
    assert floor is None
    assert origin is None


def test_f44_explicit_default_and_custom_bindings_return_floor_and_origin(
    tmp_path: Path,
) -> None:
    from ai_dev_loop.scheduler.application import token_usage_capture
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    default_root = tmp_path / "default"
    default_root.mkdir()
    store = SqliteSchedulerStore(default_root / "engine.sqlite3")
    _insert_usage_attempts(default_root / "engine.sqlite3", ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(100, 0)))
        publish(conn, bound(2, vector(180, 0)))
    run_root = default_root / "artifacts" / "runs" / ("c" * 64)
    run_root.mkdir(parents=True)
    floor, origin, _stdout_close = token_usage_capture._published_floor(run_root, "2")
    assert floor is not None and floor.input_tokens == 100
    assert origin is not None and origin.input_tokens == 100

    custom = tmp_path / "custom-ledger.sqlite3"
    store = SqliteSchedulerStore(custom)
    _insert_usage_attempts(custom, ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(120, 0)))
        publish(conn, bound(2, vector(180, 0)))
    custom_root = tmp_path / "custom-state"
    custom_run = custom_root / "artifacts" / "runs" / ("d" * 64)
    custom_run.mkdir(parents=True)
    missing_floor, missing_origin, _missing_close = token_usage_capture._published_floor(
        custom_run, "2"
    )
    assert missing_floor is None and missing_origin is None
    floor, origin, _stdout_close = token_usage_capture._published_floor(
        custom_run, "2", db_path=custom
    )
    assert floor is not None and floor.input_tokens == 120
    assert origin is not None and origin.input_tokens == 120


def test_f44_stale_backup_and_unavailable_authority_are_rejected(tmp_path: Path) -> None:
    from ai_dev_loop.scheduler.application import token_usage_capture
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    live = tmp_path / "engine.sqlite3"
    store = SqliteSchedulerStore(live)
    _insert_usage_attempts(live, ("1", "2"))
    with store.begin_immediate() as conn:
        publish(conn, bound(1, vector(100, 0)))
        publish(conn, bound(2, vector(180, 0)))
    backup = tmp_path / "stale-backup.sqlite3"
    backup.write_bytes(live.read_bytes())
    live.unlink()
    run_root = tmp_path / "artifacts" / "runs" / ("e" * 64)
    run_root.mkdir(parents=True)
    floor, origin, _stdout_close = token_usage_capture._published_floor(run_root, "2")
    assert floor is None and origin is None
    floor, origin, _stdout_close = token_usage_capture._published_floor(
        run_root, "2", db_path=tmp_path / "missing.sqlite3"
    )
    assert floor is None and origin is None
    del backup


def _capture_after_sparse_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notices: list[tuple[dict, dict | None]],
    stdout: ProviderNativeUsage,
    *,
    origin: ProviderNativeUsage | None,
):
    path = local(tmp_path, monkeypatch)
    prior = _joint_usage(100, cached=90)
    write(
        path,
        [
            *task("a", None, at=NOW - timedelta(seconds=6))[:-1],
            _token_count(prior.model_dump(), NOW - timedelta(seconds=6), last=prior.model_dump()),
            task("a", None, at=NOW - timedelta(seconds=6))[-1],
        ],
    )
    write(path, task("b", 120, at=NOW - timedelta(seconds=4), last=20))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    _write_notices(path, "c", notices)
    return codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        has_stdout=True,
        stdout_endpoint=stdout,
        floor=origin,
        origin=origin,
    )


def test_f31_sparse_cache_growth_keeps_final_ten_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(
        path,
        [
            *task("a", None, at=NOW - timedelta(seconds=6))[:-1],
            _token_count(
                _cache_usage(100, 20), NOW - timedelta(seconds=6), last=_cache_usage(100, 20)
            ),
            task("a", None, at=NOW - timedelta(seconds=6))[-1],
        ],
    )
    write(path, task("b", 120, at=NOW - timedelta(seconds=4), last=20))
    raw = path.read_bytes()
    invocation = {
        "session_id": SID,
        "model": "gpt-5.5",
        "usage_prefix": RolloutPrefix(
            size=len(raw), sha256=hashlib.sha256(raw).hexdigest()
        ).model_dump(),
        "usage_window_start": (NOW - timedelta(seconds=1)).isoformat(),
    }
    end = ProviderNativeUsage.model_validate(_cache_usage(130, 40))
    _write_notices(path, "c", [(_cache_usage(130, 40), usage(10))])
    captured = codex_rollout.capture(
        invocation,
        SID,
        start=NOW - timedelta(seconds=1),
        stop=NOW,
        turn="c",
        has_stdout=True,
        stdout_endpoint=end,
        floor=ProviderNativeUsage.model_validate({**usage(120), "cached_input_tokens": 20}),
        origin=_native(120),
    )
    interval = RolloutInterval.model_validate(captured["usage_rollout"])
    assert difference(interval.end, interval.base).input_tokens == 10


@pytest.mark.parametrize(
    ("written", "cached", "accepted"),
    [(40, None, False), (40, 92, False), (37, None, True)],
    ids=["forty-writes", "ninety-two-reads", "thirty-seven-writes"],
)
def test_f31_sparse_prefix_carries_read_bound_into_later_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: int,
    cached: int | None,
    accepted: bool,
) -> None:
    end = _joint_usage(130, cached=cached, written=written)
    captured = _capture_after_sparse_prefix(
        tmp_path,
        monkeypatch,
        [(end.model_dump(), _cache_usage(10, 3))],
        end,
        origin=_joint_usage(120),
    )
    if accepted:
        interval = RolloutInterval.model_validate(captured["usage_rollout"])
        assert difference(interval.end, interval.base).input_tokens == 10
        return
    assert captured.get("usage_rollout_error") in {
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
    }
    assert "usage_rollout" not in captured


def test_f31_recovery_rejects_carried_reads_plus_local_increment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    prior = _joint_usage(100, cached=90)
    write(
        path,
        [
            *task("a", None, at=NOW - timedelta(seconds=8))[:-1],
            _token_count(prior.model_dump(), NOW - timedelta(seconds=8), last=prior.model_dump()),
            task("a", None, at=NOW - timedelta(seconds=8))[-1],
        ],
    )
    write(path, task("b", 120, at=NOW - timedelta(seconds=5), last=20))
    end = _joint_usage(130, written=40)
    write(
        path,
        [
            *task("c", None, at=NOW - timedelta(seconds=2))[:-1],
            _token_count(end.model_dump(), NOW - timedelta(seconds=2), last=_cache_usage(10, 3)),
            task("c", None, at=NOW - timedelta(seconds=2))[-1],
        ],
    )
    attempts = [
        _session_attempt(
            stdout_turn="a",
            endpoint=prior,
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=9)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a2",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            endpoint=_native(120),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=6)).isoformat(),
            completed_at=(NOW - timedelta(seconds=4)).isoformat(),
        ),
        _session_attempt(
            attempt_id="a3",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=end,
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=3)).isoformat(),
            completed_at=(NOW - timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[2]
    amount = None
    if failed.diagnostic not in {"codex_rollout_attribution_gap", "codex_rollout_conflict"}:
        if failed.rollout is not None:
            amount = difference(failed.rollout.end, failed.rollout.base).input_tokens
        elif failed.endpoint is not None and attempts[1].endpoint is not None:
            amount = failed.endpoint.input_tokens - attempts[1].endpoint.input_tokens
    assert amount is None
    assert failed.diagnostic in {"codex_rollout_attribution_gap", "codex_rollout_conflict"}


def test_f46_recovery_keeps_only_final_local_increment_after_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = local(tmp_path, monkeypatch)
    write(path, task("a", 100, at=NOW - timedelta(seconds=10), last=100))
    write(path, task("b", None, at=NOW - timedelta(seconds=8)))
    write(path, task("c", 150, at=NOW - timedelta(seconds=6), last=40))
    _write_notices(
        path,
        "d",
        [(usage(170), usage(10)), (usage(180), usage(10))],
        at=NOW - timedelta(seconds=4),
    )
    write(path, task("e", 210, at=NOW, last=30))
    attempts = [
        _attempt(
            scope="turn",
            stdout_turn="a",
            endpoint=_native(100),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=11)).isoformat(),
            completed_at=(NOW - timedelta(seconds=9)).isoformat(),
        ),
        _attempt(
            attempt_id="a2",
            scope="turn",
            bootstrap=False,
            previous_attempt_id="a1",
            causal_order=2,
            stdout_turn="b",
            launch_at=(NOW - timedelta(seconds=8, milliseconds=500)).isoformat(),
            completed_at=(NOW - timedelta(seconds=7)).isoformat(),
        ),
        _attempt(
            attempt_id="a3",
            scope="turn",
            bootstrap=False,
            previous_attempt_id="a2",
            causal_order=3,
            stdout_turn="c",
            endpoint=_native(40),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=6, milliseconds=500)).isoformat(),
            completed_at=(NOW - timedelta(seconds=5)).isoformat(),
        ),
        _attempt(
            attempt_id="a4",
            scope="turn",
            bootstrap=False,
            previous_attempt_id="a3",
            causal_order=4,
            stdout_turn="d",
            launch_at=(NOW - timedelta(seconds=4, milliseconds=500)).isoformat(),
            completed_at=(NOW - timedelta(seconds=2)).isoformat(),
        ),
        _attempt(
            attempt_id="a5",
            scope="turn",
            bootstrap=False,
            previous_attempt_id="a4",
            causal_order=5,
            stdout_turn="e",
            endpoint=_native(30),
            already_proven=True,
            closed=True,
            launch_at=(NOW - timedelta(seconds=1)).isoformat(),
            completed_at=(NOW + timedelta(seconds=1)).isoformat(),
        ),
    ]
    recover_codex_attempts(attempts)
    failed = attempts[3]
    amount = None
    if failed.rollout is not None:
        amount = difference(failed.rollout.end, failed.rollout.base).input_tokens
    elif failed.endpoint is not None:
        amount = failed.endpoint.input_tokens
    assert amount == 20
    successor = attempts[4]
    assert successor.endpoint is not None
    assert successor.endpoint.input_tokens == 30


def _sixth_boundary_chain():
    items = _f30_items()
    items[6] = items[5].model_copy(
        update={"attempt_id": "6", "dispatch_id": "d6", "previous_attempt_id": "5"}
    )
    items[5] = bound(5, None, closed=False, observations=(), source_digest=None, ordinal=0)
    return items


@pytest.mark.parametrize("change", ["other-process", "rollback", "savepoint"])
def test_f30_distant_change_invalidates_warm_chain(tmp_path: Path, change: str) -> None:
    """Publish the disputed amount before any cold reconstruction can repair the cache."""
    import subprocess
    import sys

    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    path = tmp_path / "engine.sqlite3"
    store = SqliteSchedulerStore(path)
    items = _sixth_boundary_chain()
    for index in (1, 3, 4, 5):
        with store.begin_immediate() as conn:
            publish(conn, items[index])

    if change == "other-process":
        subprocess.run(
            [
                sys.executable,
                "-c",
                """import sys
from pathlib import Path
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary
from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore
with SqliteSchedulerStore(Path(sys.argv[1])).begin_immediate() as conn:
    publish(conn, CodexBoundary.model_validate_json(sys.argv[2]))
""",
                str(path),
                items[2].model_dump_json(),
            ],
            check=True,
            timeout=60,
        )
    elif change == "rollback":
        with pytest.raises(RuntimeError, match="undo late write"), store.begin_immediate() as conn:
            publish(conn, items[2])
            raise RuntimeError("undo late write")
    else:
        with store.begin_immediate() as conn:
            conn.execute("SAVEPOINT late")
            publish(conn, items[2])
            conn.execute("ROLLBACK TO late")
            conn.execute("RELEASE late")
    with store.begin_immediate() as conn:
        publish(conn, items[6])
    with store.begin_read() as conn:
        sixth = selected(conn, "6")
        assert sixth is not None
        if change == "other-process":
            assert _selected_amount(sixth) is None
            assert sixth[1].diagnostic == "codex_counter_discontinuity"
        else:
            assert _selected_amount(sixth) == 30


@pytest.mark.parametrize("separator", ["#", "?", "%23"])
@pytest.mark.parametrize("sibling", [False, True])
def test_f44_literal_database_path_is_always_read_only(
    tmp_path: Path, separator: str, sibling: bool
) -> None:
    from ai_dev_loop.scheduler.application.token_usage_capture import _published_floor
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    def seed(path: Path, first: int) -> None:
        store = SqliteSchedulerStore(path)
        _insert_usage_attempts(path, ("1", "2"))
        with store.begin_immediate() as conn:
            publish(conn, bound(1, vector(first, 0)))
            publish(conn, bound(2, vector(180, 0)))

    run = tmp_path / "artifacts" / "runs" / ("a" * 64)
    run.mkdir(parents=True)
    target = tmp_path / f"custom{separator}two.sqlite3"
    other = tmp_path / ("custom#two.sqlite3" if separator == "%23" else "custom")
    seed(target, 120)
    if sibling:
        seed(other, 100)
    before = target.read_bytes()
    floor, origin, _ = _published_floor(run, "2", db_path=target)
    assert other.exists() == sibling
    assert floor is not None and floor.input_tokens == 120
    assert origin is not None and origin.input_tokens == 120
    assert target.read_bytes() == before


def test_f31_reasoning_floor_stops_at_output_reset() -> None:
    previous = vector(160, 20, r=4)
    reset = vector(210, 0)
    revalidate_spans(
        [SpanConstraint(previous, reset, {})], origin=previous, endpoint=reset, floor=previous
    )


def test_f31_reasoning_floor_still_applies_to_comparable_output() -> None:
    previous = vector(160, 20, r=4)
    end = vector(210, 25, r=3)
    with pytest.raises(AttributionGap):
        revalidate_spans(
            [SpanConstraint(vector(160, 20), end, {})],
            origin=vector(160, 20),
            endpoint=end,
            floor=previous,
        )
