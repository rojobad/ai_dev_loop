"""I-01..07 production capture, preview, publication and SQLite restore."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import permutations

import pytest
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase31_3_preview import _preview
from tests.integration.test_phase31_4_publication import _apply
from tests.integration.test_phase31_5_codex_recovery import (
    _cache_usage,
    _checkpoint,
    _implementer_rows,
    _lineage_total,
    _preview_rollouts,
    _publish_rollouts,
    _run_implementer_amount,
    _run_local_steps,
    _sqlite_implementer_correction,
    _sqlite_implementer_initial,
    _with_rollouts,
    usage,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import _run_until, _submit, _tick

from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.token_usage_query import scheduler_usage

ORDERS = tuple("".join(item) for item in permutations("abc"))
P1_EVENTS = {
    "a": {"total": usage(180), "last": _cache_usage(10, 3)},
    "b": {"total": usage(180), "last": usage(50)},
    "c": {"total": _cache_usage(180, 2), "last": usage(10)},
}


def _extend_fake(monkeypatch, *, skip: tuple[int, ...] = (), empties: int = 0) -> None:
    from tests.integration import test_phase31_5_codex_recovery as recovery

    original = recovery._with_rollouts

    def wrapper(fake_clis, *args, **kwargs):
        original(fake_clis, *args, **kwargs)
        exe = fake_clis["bin_dir"] / "codex"
        text = exe.read_text()
        if skip:
            key = 'if not (counter==1 and os.environ.get("NO_TARGET")'
            assert text.count(key) == 1
            text = text.replace(
                key,
                "if not (counter in "
                + repr(skip)
                + ' or counter==1 and os.environ.get("NO_TARGET")',
            )
        if empties > 1:
            lines = text.splitlines(keepends=True)
            index = next(
                i
                for i, line in enumerate(lines)
                if 'if counter==0 and os.environ.get("EMPTY_TASK")' in line
            )
            pair = "".join(lines[index + 1 : index + 3])
            assert "task_started" in pair and "task_complete" in pair
            text = text.replace(
                pair,
                "".join(pair.replace('turn_id="gap"', f'turn_id="gap{n}"') for n in range(empties)),
            )
        exe.write_text(text)

    monkeypatch.setattr(recovery, "_with_rollouts", wrapper)
    monkeypatch.setattr(
        "tests.integration.test_phase31_5_attribution_invariants._with_rollouts",
        wrapper,
        raising=False,
    )


def _amounts(preview, runs: list[str]) -> list[int | None]:
    rows = []
    for run in runs:
        rows.extend(
            sorted(_implementer_rows(preview, run), key=lambda item: item.stage != "initial")
        )
    return [item.corrected.total_tokens for item in rows]


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("session_scope", [True, False], ids=["session", "turn"])
@pytest.mark.parametrize("k", [0, 1], ids=["k0", "k1"])
def test_g1_unmeasured_gap_keeps_two_hundred(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    k: int,
) -> None:
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    if k:
        monkeypatch.setenv("NO_SUCCESSOR_COUNTERS", "1")
        _extend_fake(monkeypatch, skip=tuple(range(3, 2 + k)))
    stdout_mid = 170 if session_scope else 70
    stdout_end = 210 if session_scope else 30
    stdout = [usage(100), usage(stdout_mid), *([None] * k), None, usage(stdout_end)]
    totals = [100, 120, *([145] * k), 180, 210]
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=totals,
        steps={f"{2 + k}": [{"total": usage(n), "last": usage(10)} for n in (150, 180)]},
        stdout=stdout,
    )
    expected = [100, 70, *([None] * k), None, 30]
    if not historical:
        live = [
            _sqlite_implementer_initial(scheduler_paths, runs[0]).known_total_tokens,
            *[
                _sqlite_implementer_correction(scheduler_paths, run).known_total_tokens
                for run in runs
            ],
        ]
        assert live == expected
        assert _lineage_total(scheduler_paths, runs[-1]) == 200
    preview = _preview_rollouts(scheduler_paths)
    amounts = _amounts(preview, runs)
    rows = [
        row
        for run in runs
        for row in sorted(_implementer_rows(preview, run), key=lambda item: item.stage != "initial")
    ]
    assert amounts == expected
    disputed = _implementer_rows(preview, runs[-2])[0]
    assert disputed.corrected.total_tokens is None
    assert disputed.classification == "unknown"
    assert rows[-2].corrected.total_tokens is None
    assert rows[-1].corrected.total_tokens == 30
    _publish_rollouts(scheduler_paths, preview)
    after = [
        _sqlite_implementer_initial(scheduler_paths, runs[0]).known_total_tokens,
        *[_sqlite_implementer_correction(scheduler_paths, run).known_total_tokens for run in runs],
    ]
    assert after == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200


@pytest.mark.parametrize("order", ORDERS, ids=[f"P1-{order}" for order in ORDERS])
def test_p1_six_orders_keep_one_hundred(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, order: str
) -> None:
    monkeypatch.setenv("NO_TARGET", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"2": [P1_EVENTS[key] for key in order]},
        stdout=[usage(100), None, None, usage(210)],
        totals=[100, 140, 180, 210],
    )
    preview = _preview_rollouts(scheduler_paths)
    amounts = _amounts(preview, runs)
    assert amounts[0] == 100
    assert amounts[1:] == [None, None, None]
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        assert _lineage_total(scheduler_paths, runs[-1]) == 100
    else:
        assert _lineage_total(scheduler_paths, runs[-1]) in {100, None}


@pytest.mark.parametrize("reverse", [False, True], ids=["cache-first", "plain-first"])
@pytest.mark.parametrize("empties", [0, 1], ids=["empty-0", "empty-1"])
def test_t1_empty_tail_keeps_live_cache(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    reverse: bool,
    empties: int,
) -> None:
    if empties:
        monkeypatch.setenv("EMPTY_TASK", "1")
        if empties > 1:
            _extend_fake(monkeypatch, empties=empties)
    notices = [
        {"total": usage(100), "last": _cache_usage(100, 3)},
        {"total": usage(100), "last": usage(100)},
    ]
    if reverse:
        notices.reverse()
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"0": notices},
        stdout=[usage(100), None, usage(210)],
        totals=[100, 140, 210],
    )
    initial = _sqlite_implementer_initial(scheduler_paths, runs[0])
    assert initial.known_total_tokens == 100
    assert initial.categories["cache_read"].known_total == 3
    plain = _preview(scheduler_paths)
    recovered = _preview_rollouts(scheduler_paths)
    for preview in (plain, recovered):
        row = next(item for item in _implementer_rows(preview, runs[0]) if item.stage == "initial")
        assert row.corrected.total_tokens == 100
        assert row.corrected.cache_read == 3
    _publish_rollouts(scheduler_paths, recovered)
    after = _sqlite_implementer_initial(scheduler_paths, runs[0])
    assert after.known_total_tokens == 100
    assert after.categories["cache_read"].known_total == 3


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("stdout_match", [False, True], ids=["stdout-absent", "stdout-150"])
def test_s1_foreign_thirty_stays_out(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    stdout_match: bool,
) -> None:
    monkeypatch.setenv("FOREIGN_MODEL", "1")
    stdout = [usage(100), usage(150) if stdout_match else None, usage(210)]
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 140, 210],
        steps={"1": [{"total": usage(n), "last": usage(10)} for n in (140, 150)]},
        stdout=stdout,
    )
    preview = _preview_rollouts(scheduler_paths)
    preview_failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert preview_failed.corrected.total_tokens == 20
    assert preview_failed.classification == "partial"
    assert _run_implementer_amount(preview, runs[-1]) == 60
    _publish_rollouts(scheduler_paths, preview)
    after = _sqlite_implementer_correction(scheduler_paths, runs[0])
    assert after.known_total_tokens == 20
    assert after.coverage == "partial"
    assert _lineage_total(scheduler_paths, runs[-1]) == 180


def test_reviewer_gap_and_repeat_do_not_duplicate(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    test_f36_reviewer_gap_and_repeat_are_exact(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )


def test_s2_plain_preview_does_not_open_sessions(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"1": [{"total": usage(140), "last": usage(40)}]},
        stdout=[usage(100), None, usage(210)],
    )
    opened = {"n": 0}
    original = __import__(
        "ai_dev_loop.scheduler.application.codex_rollout", fromlist=["_rollout_fd"]
    )._rollout_fd

    def counted(*args, **kwargs):
        opened["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr("ai_dev_loop.scheduler.application.codex_rollout._rollout_fd", counted)
    plain = _preview(scheduler_paths)
    assert opened["n"] == 0
    recovered = _preview_rollouts(scheduler_paths)
    assert recovered.fit_to_publish
    del runs, plain


def _live_amounts(paths, runs):
    return [
        _sqlite_implementer_initial(paths, runs[0]).known_total_tokens,
        *[_sqlite_implementer_correction(paths, run).known_total_tokens for run in runs],
    ]


def test_f29_historical_stdout_cache_rejects_larger_local_read(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=True,
        steps={"1": [{"total": usage(110), "last": _cache_usage(10, 3)}]},
        stdout=[usage(100), _cache_usage(110, 2), usage(210)],
        totals=[100, 110, 210],
    )
    preview = _preview_rollouts(scheduler_paths)
    failed = _implementer_rows(preview, runs[0])
    correction = next(item for item in failed if item.stage == "correction")
    assert correction.corrected.cache_read != 3
    assert correction.corrected.total_tokens != 10 or correction.corrected.cache_read != 3
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        after = _sqlite_implementer_correction(scheduler_paths, runs[0])
        assert after.categories["cache_read"].known_total != 3


def test_f31_below_floor_session_stdout_keeps_one_seventy(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={},
        stdout=[usage(100), usage(170), None, usage(150), usage(210)],
        totals=[100, 170, 145, 150, 210],
    )
    assert _live_amounts(scheduler_paths, runs)[-1] != 60
    assert _lineage_total(scheduler_paths, runs[-1]) == 170
    preview = _preview_rollouts(scheduler_paths)
    amounts = _amounts(preview, runs)
    assert amounts[-1] != 60
    assert sum(item or 0 for item in amounts) == 170


def test_f31_g1_successor_stdout_uses_disputed_close(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("NO_TARGET", "1")
    _extend_fake(monkeypatch, skip=(3,))
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"2": [{"total": usage(n), "last": usage(10)} for n in (150, 180)]},
        stdout=[usage(100), usage(170), None, usage(210)],
        totals=[100, 120, 180, 210],
    )
    assert _live_amounts(scheduler_paths, runs) == [100, 70, None, 30]
    assert _lineage_total(scheduler_paths, runs[-1]) == 200
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == [100, 70, None, 30]
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == [100, 70, None, 30]
    assert _lineage_total(scheduler_paths, runs[-1]) == 200


@pytest.mark.parametrize("reverse", [False, True], ids=["ten-first", "fifty-first"])
def test_f32_rollback_order_keeps_live_successor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, reverse: bool
) -> None:
    notices = [
        {"total": usage(150), "last": usage(10)},
        {"total": usage(150), "last": usage(50)},
        {"total": usage(180), "last": usage(10)},
    ]
    if reverse:
        notices[0], notices[1] = notices[1], notices[0]
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"2": notices},
        stdout=[usage(100), usage(170), None, usage(210)],
        totals=[100, 170, 180, 210],
    )
    expected = [100, 70, None, 30]
    live = _live_amounts(scheduler_paths, runs)
    assert live == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == expected
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200


def test_f33_live_g2_suffix_matches_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={
            "2": [
                {"total": usage(150), "last": usage(10)},
                {"total": usage(180), "last": usage(10)},
                {"total": usage(190), "last": usage(10)},
            ]
        },
        stdout=[usage(100), usage(170), None, usage(210)],
        totals=[100, 170, 190, 210],
    )
    expected = [100, 70, 10, 20]
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200
    preview = _preview_rollouts(scheduler_paths)
    rows = [
        row
        for run in runs
        for row in sorted(_implementer_rows(preview, run), key=lambda item: item.stage != "initial")
    ]
    assert [row.corrected.total_tokens for row in rows] == expected
    assert rows[2].classification == "partial"
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("stdout_match", [False, True], ids=["stdout-absent", "stdout-150"])
def test_f34_live_s1_keeps_local_twenty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    stdout_match: bool,
) -> None:
    monkeypatch.setenv("FOREIGN_MODEL", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 140, 210],
        steps={"1": [{"total": usage(n), "last": usage(10)} for n in (140, 150)]},
        stdout=[usage(100), usage(150) if stdout_match else None, usage(210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens == 20
    assert failed.classification == "partial"
    assert _run_implementer_amount(preview, runs[-1]) == 60
    if not historical:
        live_failed = _sqlite_implementer_correction(scheduler_paths, runs[0])
        assert live_failed.known_total_tokens == 20
        assert live_failed.coverage == "partial"
        assert _live_amounts(scheduler_paths, runs) == [100, 20, 60]
        assert _lineage_total(scheduler_paths, runs[-1]) == 180
    _publish_rollouts(scheduler_paths, preview)
    after = _sqlite_implementer_correction(scheduler_paths, runs[0])
    assert after.known_total_tokens == 20
    assert after.coverage == "partial"
    assert _lineage_total(scheduler_paths, runs[-1]) == 180


def _reviewer_rows(preview):
    rows = [item for item in preview.attempts if item.role == "reviewer"]
    by_id = {item.attempt_id: item for item in rows}
    heads = [item for item in rows if item.previous_attempt_id not in by_id]
    ordered = []
    current = heads[0] if heads else None
    seen: set[str] = set()
    while current is not None and current.attempt_id not in seen:
        ordered.append(current)
        seen.add(current.attempt_id)
        nxt = [item for item in rows if item.previous_attempt_id == current.attempt_id]
        current = nxt[0] if nxt else None
    return ordered or rows


def _reviewer_snapshot(preview):
    return [
        (
            item.corrected.total_tokens,
            item.classification,
            tuple(item.diagnostics),
            item.original.total_tokens,
        )
        for item in _reviewer_rows(preview)
    ]


def test_f36_reviewer_gap_and_repeat_are_exact(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "REVIEW", [33, 33, 66])
    exe = fake_clis["bin_dir"] / "codex"
    text = exe.read_text()
    key = 'if not (counter==1 and os.environ.get("NO_TARGET")'
    assert text.count(key) == 1
    exe.write_text(
        text.replace(
            key,
            'if not (counter in (2,) or counter==1 and os.environ.get("NO_TARGET")',
        )
    )
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv(
        "LOCAL_STEPS_BY_COUNTER",
        json.dumps(
            {
                "0": [
                    {"total": usage(33), "last": usage(33)},
                    {"total": usage(33), "last": usage(33)},
                ]
            }
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), usage(140), usage(210)]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps([usage(33), usage(33), None])
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    _run_until(tick, source, "completed", limit=240)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    observed = _reviewer_snapshot(preview)
    assert [row[0] for row in observed] == [33, 0, None]
    assert observed[0][1] == "known"
    assert observed[1][1] == "known"
    assert observed[1][0] == 0
    assert observed[2][0] is None
    assert observed[2][1] == "unknown"
    assert observed[2][2] == ("codex_rollout_unverified",)
    assert observed[0][2] == ()
    assert observed[1][2] == ()
    replay = _preview_rollouts(scheduler_paths)
    assert replay.proposal_digest == preview.proposal_digest
    assert _reviewer_snapshot(replay) == observed
    assert preview.fit_to_publish
    _publish_rollouts(scheduler_paths, preview)
    after = _preview_rollouts(scheduler_paths)
    assert _reviewer_snapshot(after) == observed
    report = scheduler_usage(
        source, db_path=scheduler_paths["db_path"], artifact_root=scheduler_paths["artifact_root"]
    )
    reviewer = next(item for item in report.direct.breakdowns if item.role == "reviewer")
    assert reviewer.known_total_tokens == 33
    assert reviewer.coverage == "partial"
    assert reviewer.unknown_attempts >= 1


def _plain_amounts(preview, runs: list[str]) -> list[int | None]:
    return _amounts(preview, runs)


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
def test_f29_multi_checkpoint_cache_span_rejects_three_reads(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(150, 32), usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [
                {"total": _cache_usage(140, 30), "last": usage(10)},
                {"total": usage(150), "last": _cache_usage(10, 3)},
            ],
        },
    )
    preview = _preview_rollouts(scheduler_paths)
    amounts = _amounts(preview, runs)
    assert amounts[1] is None
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens is None
    assert failed.corrected.cache_read != 3
    if not historical:
        live = _live_amounts(scheduler_paths, runs)
        assert live[1] is None


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("conflict", [False, True], ids=["single-last", "conflicting-lasts"])
def test_f29_predecessor_stdout_cache_rejects_larger_local_read(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    conflict: bool,
) -> None:
    lasts = [{"total": usage(180), "last": _cache_usage(10, 3)}]
    if conflict:
        lasts.append({"total": usage(180), "last": usage(50)})
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 180, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(180, 22), usage(210)],
        steps={
            "0": [{"total": usage(100), "last": usage(100)}],
            "1": lasts,
        },
    )
    preview = _preview_rollouts(scheduler_paths)
    amounts = _amounts(preview, runs)
    assert amounts[1] is None
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens is None
    assert failed.corrected.cache_read != 3
    if not historical:
        assert _live_amounts(scheduler_paths, runs)[1] is None
    del runs


def test_f29_earlier_constrained_point_then_advance_rejects_cache(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 140, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(140, 2), usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": usage(140), "last": usage(10)},
            ],
        },
    )
    preview = _preview_rollouts(scheduler_paths)
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens is None
    assert failed.corrected.cache_read != 3
    assert _live_amounts(scheduler_paths, runs)[1] is None
    assert _amounts(preview, runs)[1] is None


def test_f31_sparse_cache_growth_keeps_one_thirty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 120, 130],
        stdout=[_cache_usage(100, 20), usage(120), _cache_usage(130, 40)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": [{"total": _cache_usage(130, 40), "last": usage(10)}],
        },
    )
    assert _live_amounts(scheduler_paths, runs) == [100, 20, 10]
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == [100, 20, 10]
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == [100, 20, 10]


def test_f33_turn_scope_live_suffix_matches_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 170, 190, 210],
        stdout=[usage(100), usage(70), None, usage(20)],
        steps={
            "2": [
                {"total": usage(150), "last": usage(10)},
                {"total": usage(180), "last": usage(10)},
                {"total": usage(190), "last": usage(10)},
            ]
        },
    )
    expected = [100, 70, 10, 20]
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == expected
    rows = [
        row
        for run in runs
        for row in sorted(_implementer_rows(preview, run), key=lambda item: item.stage != "initial")
    ]
    assert rows[2].classification == "partial"
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 200


@pytest.mark.parametrize(
    "malformed", ["complete", "context"], ids=["foreign-complete", "foreign-context"]
)
def test_f34_foreign_identity_mismatch_is_ambiguous(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, malformed: str
) -> None:
    from tests.integration import test_phase31_5_codex_recovery as recovery

    original = recovery._with_rollouts

    def wrapper(fake_clis, *args, **kwargs):
        original(fake_clis, *args, **kwargs)
        exe = fake_clis["bin_dir"] / "codex"
        text = exe.read_text()
        marker = (
            'if value==140 and (os.environ.get("FOREIGN_TASK") or os.environ.get("FOREIGN_MODEL")):'
        )
        start = text.index(marker)
        end = text.index('if value==140 and os.environ.get("COUNTERLESS_FOREIGN_BEFORE")', start)
        block = text[start:end]
        if malformed == "complete":
            updated = block.replace(
                'emit("event_msg",type="task_complete",turn_id="foreign")',
                'emit("event_msg",type="task_complete",turn_id=turn)',
                1,
            )
        else:
            updated = block.replace(
                'emit("turn_context",turn_id="foreign",model="unrelated")',
                'emit("turn_context",turn_id=turn,model="unrelated")',
                1,
            )
        assert updated != block
        exe.write_text(text[:start] + updated + text[end:])

    monkeypatch.setattr(recovery, "_with_rollouts", wrapper)
    monkeypatch.setenv("FOREIGN_MODEL", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 140, 210],
        steps={"1": [{"total": usage(n), "last": usage(10)} for n in (140, 150)]},
        stdout=[usage(100), None, usage(210)],
    )
    live = _live_amounts(scheduler_paths, runs)
    assert live[1] != 20
    preview = _preview_rollouts(scheduler_paths)
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens != 20
    assert failed.classification in {"unknown", "conflict"}


def test_f37_v1_rollback_does_not_credit_sixty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=True,
        totals=[100, 80, 140],
        stdout=[usage(100), usage(80), usage(140)],
        steps={},
    )
    preview = _preview(scheduler_paths)
    assert preview.algorithm_version == "history-recalculate-v1"
    assert _plain_amounts(preview, runs) == [100, None, None]
    _apply(scheduler_paths, preview.proposal_digest)
    assert _live_amounts(scheduler_paths, runs) == [100, None, None]


@pytest.mark.parametrize("closed", [True, False], ids=["with-160", "without-160"])
def test_f39_internal_rollback_keeps_independent_suffix(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, closed: bool
) -> None:
    steps = [140, 120, 150, 160] if closed else [140, 120, 150]
    end = 160 if closed else 150
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, end, 210],
        stdout=[usage(100), None, usage(210)],
        steps={"1": [{"total": usage(n), "last": usage(10)} for n in steps]},
    )
    expected = [100, 10, 50] if closed else [100, None, 60]
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live == expected
    assert recovered == expected
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == (160 if closed else 160)


def _write_usage(total: int, written: int) -> dict[str, int]:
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


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize(
    ("steps", "stdout_mid"),
    [
        (
            [
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": usage(150), "last": _cache_usage(10, 3)},
            ],
            _cache_usage(150, 24),
        ),
        (
            [
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": usage(150), "last": usage(10)},
            ],
            _cache_usage(150, 22),
        ),
    ],
    ids=["two-disjoint-reads", "one-read-against-stdout"],
)
def test_f29_disjoint_span_cache_rejects_impossible_reads(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    steps: list[dict[str, dict[str, int]]],
    stdout_mid: dict[str, int],
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), stdout_mid, usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": steps,
        },
    )
    preview = _preview_rollouts(scheduler_paths)
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens is None
    assert failed.corrected.cache_read != 3
    assert _amounts(preview, runs)[1] is None
    if not historical:
        assert _live_amounts(scheduler_paths, runs)[1] is None
        assert _sqlite_implementer_correction(scheduler_paths, runs[0]).known_total_tokens is None
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        assert _sqlite_implementer_correction(scheduler_paths, runs[0]).known_total_tokens is None


def test_f29_compatible_cache_span_keeps_fifty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(150, 31), usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [
                {"total": _cache_usage(140, 30), "last": _cache_usage(10, 3)},
                {"total": usage(150), "last": usage(10)},
            ],
        },
    )
    assert _live_amounts(scheduler_paths, runs) == [100, 50, 60]
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == [100, 50, 60]
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == [100, 50, 60]


@pytest.mark.parametrize("kind", ["write", "reasoning"])
def test_f29_write_and_reasoning_live_matches_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, kind: str
) -> None:
    if kind == "write":
        prior = _write_usage(100, 20)
        stdout_mid = _write_usage(180, 22)
        last = _write_usage(10, 3)
        total = usage(180)
        stdout_end = usage(210)
        totals = [100, 180, 210]
    else:
        prior = _reason_usage(100, 10, 20)
        stdout_mid = _reason_usage(180, 20, 22)
        last = _reason_usage(10, 10, 3)
        total = _reason_usage(180, 20, 0)
        stdout_end = _reason_usage(210, 20, 0)
        totals = [110, 200, 230]
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=totals,
        stdout=[prior, stdout_mid, stdout_end],
        steps={
            "0": [{"total": prior, "last": prior}],
            "1": [{"total": total, "last": last}],
        },
    )
    preview = _preview_rollouts(scheduler_paths)
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.corrected.total_tokens is None
    assert _live_amounts(scheduler_paths, runs)[1] is None
    assert _amounts(preview, runs)[1] is None


def test_f31_impossible_complement_growth_is_rejected(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 120, 130],
        stdout=[_cache_usage(100, 20), usage(120), _cache_usage(130, 60)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": [{"total": _cache_usage(130, 60), "last": usage(10)}],
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    plain = _preview(scheduler_paths)
    assert live[2] is None
    assert recovered[2] is None
    assert _amounts(plain, runs)[2] is None
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs)[2] is None


@pytest.mark.parametrize("reverse", [False, True], ids=["twenty-two-first", "twenty-three-first"])
@pytest.mark.parametrize("duplicate", [False, True], ids=["once", "duplicate"])
def test_f41_same_point_category_conflict_matches_live_and_recovery(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    reverse: bool,
    duplicate: bool,
) -> None:
    notices = [
        {"total": _cache_usage(180, 22), "last": usage(10)},
        {"total": _cache_usage(180, 23), "last": usage(10)},
    ]
    if reverse:
        notices.reverse()
    if duplicate:
        notices = [notices[0], notices[0], notices[1], notices[1]]
    notices.extend(
        [
            {"total": _cache_usage(190, 24), "last": usage(10)},
            {"total": _cache_usage(200, 25), "last": usage(10)},
        ]
    )
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 200, 210],
        stdout=[_cache_usage(100, 20), None, _cache_usage(210, 26)],
        steps={"1": notices},
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live[1] is None
    assert recovered[1] is None
    assert live == recovered
    failed = next(
        item for item in _implementer_rows(preview, runs[0]) if item.stage == "correction"
    )
    assert failed.classification in {"unknown", "conflict"}


def _rollout_file():
    from tests.integration.test_phase31_5_codex_recovery import _rollout_files

    files = _rollout_files()
    matching = [
        path for path in files if path.exists() and '"input_tokens": 190' in path.read_text()
    ]
    return matching[0] if matching else None


def _mutate_f33_rollout(kind: str) -> tuple[object, bytes]:
    path = _rollout_file()
    assert path is not None
    original = path.read_bytes()
    if kind == "unchanged":
        return path, original
    if kind == "missing":
        path.unlink()
        return path, original
    text = original.decode()
    if kind == "append":
        stamp = datetime.now(UTC).isoformat()
        extra = (
            json.dumps(
                {
                    "timestamp": stamp,
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "later-empty"},
                }
            )
            + "\n"
            + json.dumps(
                {
                    "timestamp": stamp,
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": "later-empty"},
                }
            )
            + "\n"
        )
        path.write_text(text + extra)
        path.chmod(0o600)
        return path, original
    if kind == "endpoint":
        path.write_text(
            text.replace('"input_tokens": 190', '"input_tokens": 200').replace(
                '"total_tokens": 190', '"total_tokens": 200'
            )
        )
        path.chmod(0o600)
        return path, original
    if kind == "identity":
        assert text.count('"turn_id": "turn-2"') == 3
        assert text.count('"turn_id": "turn-3"') == 0
        mutated = text.replace('"turn_id": "turn-2"', '"turn_id": "replaced-turn"')
        assert mutated.count('"turn_id": "turn-2"') == 0
        assert mutated.count('"turn_id": "replaced-turn"') == 3
        path.write_text(mutated)
        path.chmod(0o600)
        return path, original
    assert text.count('"turn_id": "turn-2"') == 3
    assert text.count('"turn_id": "turn-3"') == 0
    mutated = (
        text.replace('"turn_id": "turn-2"', '"turn_id": "replaced-turn"')
        .replace('"input_tokens": 190', '"input_tokens": 200')
        .replace('"total_tokens": 190', '"total_tokens": 200')
    )
    assert mutated.count('"turn_id": "turn-2"') == 0
    assert mutated.count('"turn_id": "replaced-turn"') == 3
    path.write_text(mutated)
    path.chmod(0o600)
    return path, original


def _disputed_selection(paths, run_id: str) -> tuple[str, int | None]:
    from ai_dev_loop.scheduler.domain.codex_usage import CodexRevision
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        row = conn.execute(
            """
            SELECT s.revision_id, r.payload
            FROM scheduler_attempts a
            JOIN scheduler_codex_usage_active s ON s.attempt_id=a.attempt_id
            JOIN scheduler_codex_usage_revisions r ON r.revision_id=s.revision_id
            WHERE a.run_id=? AND a.component='codex_implementer'
            ORDER BY a.rowid DESC LIMIT 1
            """,
            (run_id,),
        ).fetchone()
    assert row is not None
    revision = CodexRevision.model_validate_json(row[1])
    amount = (
        None if revision.contribution is None else revision.contribution.normalized.total_tokens
    )
    return str(row[0]), amount


def _rematerialize_disputed(paths, run_id: str) -> tuple[str, int | None]:
    from ai_dev_loop.integration_api.process_output_auth import authenticate_process_attempt
    from ai_dev_loop.scheduler.application.codex_usage import materialize
    from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
        ReadOnlyProtectedArtifactStore,
    )
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(paths["db_path"])
    readonly = ReadOnlyProtectedArtifactStore(paths["artifact_root"])
    with store.begin_immediate() as conn:
        attempt = conn.execute(
            """
            SELECT * FROM scheduler_attempts
            WHERE run_id=? AND component='codex_implementer'
            ORDER BY rowid DESC LIMIT 1
            """,
            (run_id,),
        ).fetchone()
        assert attempt is not None
        effect = store.get_effect_by_dispatch_id(conn, str(attempt["dispatch_id"]))
        assert effect is not None
        authenticated = authenticate_process_attempt(
            readonly.run_root(run_id),
            attempt,
            effect_kind=str(effect["effect_kind"]),
        )
        materialize(
            conn,
            attempt=attempt,
            invocation=authenticated.invocation,
            outcome=authenticated.outcome or {},
            observations=(),
        )
    return _disputed_selection(paths, run_id)


@pytest.mark.parametrize(
    "mutation",
    ["unchanged", "append", "missing", "endpoint", "identity", "identity-endpoint"],
)
def test_f40_materialize_keeps_frozen_worker_interval(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, mutation: str
) -> None:
    from ai_dev_loop.scheduler.application import usage_ingestion

    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    original = usage_ingestion.materialize
    seen: dict[str, object] = {"mutated": False, "path": None, "backup": None}

    def wrapped(conn, **kwargs):
        outcome = kwargs.get("outcome") or {}
        rollout = outcome.get("usage_rollout")
        disputed = outcome.get("usage_counter_scope") == "turn" and not rollout
        recapture = (
            isinstance(rollout, dict)
            and isinstance(rollout.get("end"), dict)
            and rollout["end"].get("input_tokens") == 190
        )
        if not seen["mutated"] and (disputed or recapture) and _rollout_file() is not None:
            path, backup = _mutate_f33_rollout(mutation)
            seen["path"] = path
            seen["backup"] = backup
            seen["mutated"] = True
        try:
            return original(conn, **kwargs)
        finally:
            if (
                recapture
                and mutation == "missing"
                and seen["backup"] is not None
                and seen["path"] is not None
            ):
                path = seen["path"]
                path.write_bytes(seen["backup"])
                path.chmod(0o600)

    monkeypatch.setattr(usage_ingestion, "materialize", wrapped)
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 170, 190, 210],
        stdout=[usage(100), usage(70), None, usage(20)],
        steps={
            "2": [
                {"total": usage(150), "last": usage(10)},
                {"total": usage(180), "last": usage(10)},
                {"total": usage(190), "last": usage(10)},
            ]
        },
    )
    expected = [100, 70, 10, 20]
    live = _live_amounts(scheduler_paths, runs)
    assert seen["mutated"] is True
    assert live[2] == 10
    if mutation == "unchanged":
        assert live == expected
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    if mutation in {"unchanged", "append", "missing"}:
        assert recovered[2] == 10
    else:
        assert recovered[2] != 20
        assert live[2] == 10
    before_revision, before_amount = _disputed_selection(scheduler_paths, runs[1])
    replay_revision, replay_amount = _rematerialize_disputed(scheduler_paths, runs[1])
    assert before_amount == 10
    assert replay_amount == 10
    assert replay_revision == before_revision
    del expected, recovered


def _joint_cache(total: int, *, cached: int | None = None, written: int | None = None):
    payload = {"input_tokens": total, "output_tokens": 0, "total_tokens": total}
    if cached is not None:
        payload["cached_input_tokens"] = cached
    if written is not None:
        payload["cache_write_input_tokens"] = written
    return payload


@pytest.mark.parametrize(
    ("steps", "stdout", "expected"),
    [
        (
            {
                "1": [
                    {"total": usage(120), "last": _cache_usage(10, 3)},
                    {"total": _cache_usage(130, 22), "last": usage(10)},
                    {"total": usage(150), "last": usage(10)},
                ]
            },
            [_cache_usage(100, 20), _cache_usage(150, 24), usage(210)],
            None,
        ),
        (
            {
                "1": [
                    {"total": _cache_usage(120, 23), "last": usage(10)},
                    {"total": usage(130), "last": _cache_usage(10, 3)},
                    {"total": usage(150), "last": usage(10)},
                ]
            },
            [_cache_usage(100, 20), _cache_usage(150, 24), usage(210)],
            None,
        ),
        (
            {
                "1": [
                    {"total": _cache_usage(120, 23), "last": usage(10)},
                    {"total": usage(130), "last": _cache_usage(10, 3)},
                    {"total": usage(150), "last": usage(10)},
                ]
            },
            [_cache_usage(100, 20), _cache_usage(150, 26), usage(210)],
            50,
        ),
    ],
    ids=["three-reads-by-120", "one-read-after-120", "compatible-twenty-six"],
)
def test_f29_intermediate_frontiers_match_live_and_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, steps, stdout, expected
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=stdout,
        steps={"0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}], **steps},
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live[1] == expected
    assert recovered[1] == expected
    if expected == 50:
        assert live == [100, 50, 60]


def test_f29_rollout_only_live_matches_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), None, usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": _cache_usage(150, 24), "last": _cache_usage(10, 3)},
            ],
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live[1] is None
    assert recovered[1] is None


@pytest.mark.parametrize("reverse", [False, True], ids=["reads-then-writes", "writes-then-reads"])
def test_f31_joint_cache_feasibility_is_rejected(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, reverse: bool
) -> None:
    first = _joint_cache(100, cached=None if reverse else 90, written=90 if reverse else None)
    last = _joint_cache(130, cached=50 if reverse else None, written=None if reverse else 50)
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 120, 130],
        stdout=[first, usage(120), last],
        steps={
            "0": [{"total": first, "last": first}],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": [{"total": last, "last": usage(10)}],
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    plain = _preview(scheduler_paths)
    assert live[2] is None
    assert recovered[2] is None
    assert _amounts(plain, runs)[2] is None
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs)[2] is None


def test_f31_joint_exact_fit_keeps_final_ten(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    first = _joint_cache(100, cached=90)
    last = _joint_cache(130, written=40)
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 120, 130],
        stdout=[first, usage(120), last],
        steps={
            "0": [{"total": first, "last": first}],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": [{"total": last, "last": usage(10)}],
        },
    )
    assert _live_amounts(scheduler_paths, runs) == [100, 20, 10]
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == [100, 20, 10]


@pytest.mark.parametrize("session_scope", [False, True], ids=["turn", "session"])
@pytest.mark.parametrize("first_last", [30, 50], ids=["proven-forty", "partial-ten"])
def test_f42_live_shares_reconstructed_predecessor_close(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    session_scope: bool,
    first_last: int,
) -> None:
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    stdout = (
        [usage(100), usage(140), None, usage(210)]
        if session_scope
        else [usage(100), usage(40), None, usage(30)]
    )
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 140, 180, 210],
        stdout=stdout,
        steps={
            "2": [
                {"total": usage(170), "last": usage(first_last)},
                {"total": usage(180), "last": usage(10)},
            ]
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    expected = 10 if first_last == 50 else 40
    assert live[2] == expected
    assert recovered[2] == expected
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs)[2] == expected
    if first_last == 30:
        assert _lineage_total(scheduler_paths, runs[-1]) == 210


def test_f42_single_checkpoint_live_keeps_reconstructed_forty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 120, 160, 210],
        stdout=[usage(100), usage(20), None, usage(50)],
        steps={"2": [{"total": usage(160), "last": usage(10)}]},
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live[2] == 40
    assert recovered[2] == 40
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs)[2] == 40


def test_f29_later_disjoint_reads_match_live_and_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    notices = [
        {"total": _cache_usage(120, 23), "last": usage(10)},
        {"total": usage(130), "last": _cache_usage(10, 3)},
        {"total": usage(140), "last": _cache_usage(10, 3)},
        {"total": usage(150), "last": usage(10)},
    ]
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(150, 27), usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": notices,
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live[1] != 50
    assert recovered[1] != 50
    if live[2] is not None:
        assert live[2] != 60
    if recovered[2] is not None:
        assert recovered[2] != 60


def test_f29_later_disjoint_reads_keep_twenty_nine_control(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=[_cache_usage(100, 20), _cache_usage(150, 29), usage(210)],
        steps={
            "0": [{"total": _cache_usage(100, 20), "last": _cache_usage(100, 20)}],
            "1": [
                {"total": _cache_usage(120, 23), "last": usage(10)},
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": usage(140), "last": _cache_usage(10, 3)},
                {"total": usage(150), "last": usage(10)},
            ],
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert live == [100, 50, 60]
    assert recovered == [100, 50, 60]


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize(
    ("written", "cached", "expected"),
    [(40, None, None), (40, 92, None), (37, None, 10)],
    ids=["forty-writes", "ninety-two-reads", "thirty-seven-writes"],
)
def test_f31_carried_reads_plus_local_increment_match_live_and_recovery(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    written: int,
    cached: int | None,
    expected: int | None,
) -> None:
    end = _joint_live_usage(130, cached=cached, written=written)
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 120, 130],
        stdout=[_joint_live_usage(100, cached=90), usage(120), end],
        steps={
            "0": [
                {
                    "total": _joint_live_usage(100, cached=90),
                    "last": _joint_live_usage(100, cached=90),
                }
            ],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": [{"total": end, "last": _cache_usage(10, 3)}],
        },
    )
    if not historical:
        live = _live_amounts(scheduler_paths, runs)
        assert live[2] == expected
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert recovered[2] == expected
    if not historical:
        plain = _plain_amounts(_preview(scheduler_paths), runs)
        assert plain[2] == expected


def _joint_live_usage(inputs: int, *, cached: int | None = None, written: int | None = None):
    payload = {"input_tokens": inputs, "output_tokens": 0, "total_tokens": inputs}
    if cached is not None:
        payload["cached_input_tokens"] = cached
    if written is not None:
        payload["cache_write_input_tokens"] = written
    return payload


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("session_scope", [False, True], ids=["turn", "session"])
def test_f42_measured_zero_live_matches_recovery(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    _extend_fake(monkeypatch, skip=(1,))
    stdout = (
        [usage(100), usage(100), None, usage(210)]
        if session_scope
        else [usage(100), usage(0), None, usage(70)]
    )
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 100, 140, 210],
        stdout=stdout,
        steps={
            "2": [
                {"total": usage(130), "last": usage(30)},
                {"total": usage(140), "last": usage(10)},
            ]
        },
    )
    if not historical:
        live = _live_amounts(scheduler_paths, runs)
        plain = _plain_amounts(_preview(scheduler_paths), runs)
        assert live == [100, 0, 40, 70]
        assert plain[2] == 40
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    expected = [100, 0, 40, 70] if not session_scope else [100, 0, 40, 70]
    assert recovered == expected
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
def test_f46_unmeasured_turn_is_not_charged_to_later_correction(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    _extend_fake(monkeypatch, skip=(1, 2))
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 110, 150, 180, 210],
        stdout=[usage(100), None, usage(40), None, usage(30)],
        steps={
            "3": [
                {"total": usage(170), "last": usage(10)},
                {"total": usage(180), "last": usage(10)},
            ]
        },
    )
    expected = [100, None, 40, 20, 30]
    if not historical:
        live = _live_amounts(scheduler_paths, runs)
        assert live == expected
        assert live[3] != 40
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert recovered == expected
    _publish_rollouts(scheduler_paths, preview)
    published = _live_amounts(scheduler_paths, runs)
    assert published == expected
    assert published[4] == 30


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
def test_f46_missing_turn_supplied_keeps_complete_thirty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 110, 150, 180, 210],
        stdout=[usage(100), usage(10), usage(40), None, usage(30)],
        steps={
            "3": [
                {"total": usage(170), "last": usage(10)},
                {"total": usage(180), "last": usage(10)},
            ]
        },
    )
    expected = [100, 10, 40, 30, 30]
    if not historical:
        assert _live_amounts(scheduler_paths, runs) == expected
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == expected


@pytest.mark.parametrize("historical", [False, True], ids=["actual", "pre-31.2"])
@pytest.mark.parametrize("first_last", [40, 10], ids=["first-forty", "first-ten"])
def test_f45_rollback_keeps_independent_suffix(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    first_last: int,
) -> None:
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 160, 210],
        stdout=[usage(100), None, usage(210)],
        steps={
            "1": [
                {"total": usage(140), "last": usage(first_last)},
                {"total": usage(120), "last": usage(10)},
                {"total": usage(150), "last": usage(10)},
                {"total": usage(160), "last": usage(10)},
            ]
        },
    )
    expected = [100, 10, 50]
    if not historical:
        live = _live_amounts(scheduler_paths, runs)
        plain = _plain_amounts(_preview(scheduler_paths), runs)
        assert live == expected
        assert plain[1] in {10, None}
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    assert recovered == expected
    _publish_rollouts(scheduler_paths, preview)
    assert _live_amounts(scheduler_paths, runs) == expected
    assert _lineage_total(scheduler_paths, runs[-1]) == 160


def test_f44_live_capture_uses_authenticated_predecessor_floor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    from ai_dev_loop.scheduler.application.token_usage_capture import _published_floor
    from ai_dev_loop.scheduler.infrastructure.paths import run_artifact_root

    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 140, 210],
        stdout=[usage(100), usage(140), usage(210)],
        steps={},
    )
    live = _live_amounts(scheduler_paths, runs)
    assert live[0] == 100
    run_root = run_artifact_root(scheduler_paths["artifact_root"], runs[0])
    # The first correction capture must see the authenticated predecessor close.
    floor, origin, _stdout_close = _published_floor(
        run_root,
        _correction_attempt_id(scheduler_paths, runs[0]),
        db_path=scheduler_paths["db_path"],
    )
    assert floor is not None and floor.input_tokens == 100
    assert origin is not None and origin.input_tokens == 100
    assert live[1] == 40


def _correction_attempt_id(paths, run_id: str) -> str:
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_read() as conn:
        row = conn.execute(
            """
            SELECT attempt_id FROM scheduler_attempts
            WHERE run_id=? AND component='codex_implementer'
            ORDER BY rowid DESC LIMIT 1
            """,
            (run_id,),
        ).fetchone()
    assert row is not None
    return str(row[0])


@pytest.mark.parametrize(
    ("first_reads", "end_reads", "valid"),
    [(3, 27, False), (3, 29, True), (None, 44, False), (None, 39, True)],
    ids=["reads-short", "reads-exact", "complement-short", "complement-fits"],
)
def test_f29_each_checkpoint_owns_only_subsequent_reads(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, first_reads, end_reads, valid
):
    # Two later increments require six reads and fourteen non-reads after 120.
    first = _cache_usage(100, 20)
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 150, 210],
        stdout=[first, _cache_usage(150, end_reads), usage(210)],
        steps={
            "0": [{"total": first, "last": first}],
            "1": [
                {"total": _cache_usage(120, 23), "last": _joint_live_usage(10, cached=first_reads)},
                {"total": usage(130), "last": _cache_usage(10, 3)},
                {"total": usage(140), "last": _cache_usage(10, 3)},
                {"total": usage(150), "last": usage(10)},
            ],
        },
    )
    live = _live_amounts(scheduler_paths, runs)
    plain = _amounts(_preview(scheduler_paths), runs)
    preview = _preview_rollouts(scheduler_paths)
    recovered = _amounts(preview, runs)
    expected = [100, 50, 60] if valid else [100, None, None]
    assert live == plain == recovered == expected
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        assert _live_amounts(scheduler_paths, runs) == expected
    else:
        assert not valid


@pytest.mark.parametrize("historical", [False, True], ids=["live", "history"])
@pytest.mark.parametrize(
    ("reads", "writes", "amount"),
    [(92, None, None), (93, None, 10), (None, 44, 20), (None, 45, None)],
    ids=["reads-short", "reads-exact", "joint-exact", "joint-over"],
)
def test_f31_sparse_categories_use_each_increment_once(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, reads, writes, amount
):
    first = _cache_usage(100, 90)
    total = 130 if writes is None else 140
    end = _joint_live_usage(total, cached=reads, written=writes)
    notices = [{"total": end, "last": _cache_usage(10, 3)}]
    if writes is not None:
        notices.insert(0, {"total": usage(130), "last": _cache_usage(10, 3)})
    runs = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 120, total],
        stdout=[first, usage(120), end],
        steps={
            "0": [{"total": first, "last": first}],
            "1": [{"total": usage(120), "last": usage(20)}],
            "2": notices,
        },
    )
    expected = [100, 20, amount]
    if not historical:
        assert _live_amounts(scheduler_paths, runs) == expected
        assert _amounts(_preview(scheduler_paths), runs) == expected
    preview = _preview_rollouts(scheduler_paths)
    assert _amounts(preview, runs) == expected
    if amount is not None:
        assert preview.fit_to_publish
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        assert _live_amounts(scheduler_paths, runs) == expected
