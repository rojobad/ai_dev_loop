"""D-01/02/03 pure arithmetic, strict counters and persisted schemas."""

import json

import jsonschema
import pytest

from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.domain.codex_usage import (
    CodexBoundary,
    CodexRevision,
    attribute,
    difference,
    endpoint,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage
from ai_dev_loop.scheduler.domain.usage_facts import MAX_SQLITE_COUNTER


def vector(i, o, c=None, r=None):
    return ProviderNativeUsage(
        input_tokens=i, output_tokens=o, cached_input_tokens=c, reasoning_output_tokens=r
    )


def bound(index, value, **overrides):
    return CodexBoundary(
        attempt_id=str(index),
        dispatch_id=f"d{index}",
        run_id="r",
        fence="f",
        envelope="a" * 64,
        role="reviewer",
        stage="review",
        session_key="b" * 64,
        bootstrap=index == 1,
        previous_attempt_id=str(index - 1) if index > 1 else None,
        source_digest="c" * 64,
        fact_digest="d" * 64,
        observations=("e" * 64,),
        evidence_digests=("f" * 64,),
        ordinal=1,
        scope="session",
        value=value,
        closed=value is not None,
    ).model_copy(update=overrides)


def test_d01_d02_sessions_gaps_and_resumption():
    a, b, c = vector(80, 20, 30, 10), vector(120, 40, 43, 15), vector(157, 53, 58, 18)
    one, two, three = bound(1, a), bound(2, b), bound(3, c)
    assert [
        attribute(cur, prev).contribution.normalized.total_tokens
        for cur, prev in ((one, None), (two, one), (three, two))
    ] == [100, 60, 50]
    assert attribute(two, None).diagnostic == "codex_boundary_gap"
    assert attribute(two, bound(1, None)).contribution is None
    assert attribute(three, two).contribution.normalized.total_tokens == 50
    assert attribute(two, bound(1, a, closed=False)).contribution is None
    assert attribute(two, bound(1, a, session_key="f" * 64)).diagnostic == "codex_session_mismatch"
    assert attribute(two, bound(1, a, scope="turn")).diagnostic == "codex_scope_changed"
    assert attribute(bound(2, b, bootstrap=True), one).contribution is None
    assert attribute(bound(2, a), one).contribution.normalized.total_tokens == 0
    assert attribute(bound(2, vector(70, 50)), one).diagnostic == "codex_counter_discontinuity"
    assert attribute(bound(1, a, session_key=None), None).contribution is None
    early_drop = bound(2, b, first_snapshot=vector(40, 10))
    assert attribute(early_drop, one).diagnostic == "codex_counter_discontinuity"
    assert endpoint([a, b, b], "session") == b
    assert endpoint([a, b], "turn") == vector(200, 60, 73, 25)
    assert difference(vector(95, 21), a) == vector(15, 1)
    assert difference(b, vector(80, 20)) == vector(40, 20)
    assert difference(b, a) == vector(40, 20, 13, 5)


def test_f02_only_proven_no_session_quota_allows_a_new_origin():
    first = bound(
        1,
        None,
        role="implementer",
        stage="initial",
        session_key=None,
        observations=(),
        diagnostic="codex_no_session_quota",
    )
    retry = bound(2, vector(80, 20), role="implementer", stage="initial", bootstrap=True)
    assert attribute(retry, first).contribution.normalized.total_tokens == 100
    assert attribute(retry, first, reused_origin=True).contribution is None
    for ambiguous in (
        None,
        first.model_copy(update={"diagnostic": "codex_session_unverified"}),
        first.model_copy(update={"bootstrap": False}),
        first.model_copy(update={"run_id": "other"}),
        first.model_copy(update={"previous_attempt_id": "earlier"}),
    ):
        assert attribute(retry, ambiguous).diagnostic == "codex_unverified_origin"


@pytest.mark.parametrize(
    "values",
    [(-1, 2), (True, 2), ("20", 1), (2, 1, 3), (4, 2, 1, 3), (MAX_SQLITE_COUNTER, 1), (None, 1)],
)
def test_d02_strict_vectors(values):
    with pytest.raises(ValueError):
        endpoint([vector(*values)], "session")


def test_d02_delta_contradictions_and_optional_fields():
    with pytest.raises(ValueError):
        difference(vector(81, 22, 50), vector(80, 20, 30))
    with pytest.raises(ValueError):
        difference(vector(81, 22, 30, 11), vector(80, 20, 30, 8))
    with pytest.raises(ValueError):
        endpoint([vector(10, 2), vector(8, 1)], "session")
    with pytest.raises(ValueError):
        endpoint([vector(1, 2)], "unverified")


def test_d03_versioned_json():
    first = bound(1, vector(80, 20))
    for name, model in (("boundary", first), ("revision", attribute(first, None))):
        schema = json.loads(schema_path(f"scheduler-codex-usage-{name}-v1.json").read_text())
        assert schema == type(model).model_json_schema()
        jsonschema.validate(model.model_dump(mode="json"), schema)
        assert type(model).model_validate_json(model.model_dump_json()) == model
    with pytest.raises(ValueError):
        CodexRevision.model_validate({**attribute(first, None).model_dump(), "coverage": "unknown"})


def test_d03_late_discontinuity_replaces_dependent_projection(tmp_path):
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    with store.begin_immediate() as conn:
        publish(conn, bound(2, vector(4, 1)))
        publish(conn, bound(3, vector(125, 35)))
        assert selected(conn, "3")[1].contribution.normalized.total_tokens == 155
        publish(conn, bound(1, vector(80, 20)))
        assert selected(conn, "2")[1].diagnostic == "codex_counter_discontinuity"
        assert selected(conn, "3")[1].diagnostic == "codex_boundary_gap"
        publish(conn, bound(4, vector(161, 49)))
        assert selected(conn, "4")[1].contribution.normalized.total_tokens == 50
        with pytest.raises(ValueError, match="conflict"):
            publish(conn, bound(4, vector(161, 49), source_digest="7" * 64))
        assert selected(conn, "4")[1].contribution.normalized.total_tokens == 50


def test_d01_conflicting_thread_and_mixed_format_are_unverified(tmp_path):
    import hashlib

    from ai_dev_loop.scheduler.application.token_usage_capture import capture_codex_usage_safely
    from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore

    root = ProtectedArtifactStore(tmp_path / "artifacts").run_root("run")
    path = "codex/events/review.jsonl"
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    completed = {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 8}}
    raw = "\n".join(
        map(
            json.dumps,
            [
                {"type": "thread.started", "thread_id": "other-thread"},
                completed,
                {**completed, "usage_scope": "turn"},
            ],
        )
    ).encode()
    (root / path).write_bytes(raw)
    result = capture_codex_usage_safely(
        run_root=root,
        run_id="run",
        session_id="bound-thread",
        role="reviewer",
        stage="review",
        scheduler_attempt_id="attempt",
        publisher_attempt_id="attempt",
        source_dispatch_id="dispatch",
        source_artifact_path=path,
        source_artifact_sha256=hashlib.sha256(raw).hexdigest(),
        capture_complete=True,
    )
    assert result.session_key is None
    assert result.codex_scope == "unverified"
    assert len(result.bindings) == 2
    assert "thread" not in json.dumps(result.outcome_fields())


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (
            {"stdout_truncated": False, "stderr_truncated": True, "review_output_truncated": True},
            True,
        ),
        ({"stdout_truncated": True, "output_incomplete": True}, False),
        ({"review_output_truncated": True}, False),
        ({"output_incomplete": True}, False),
        ({"stdout_truncated": "false"}, False),
        ({}, True),
    ],
)
def test_historical_usage_requires_complete_stdout(tmp_path, flags, expected):
    from ai_dev_loop.scheduler.application.token_usage_query import (
        _Attempt,
        _historical_codex_observations,
    )
    from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
    from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
        ReadOnlyProtectedArtifactStore,
    )

    path = "codex/events/review.jsonl"
    raw = b'{"type":"turn.completed","usage":{"input_tokens":80,"output_tokens":20}}'
    stored = ProtectedArtifactStore(tmp_path).write_bytes("run", path, raw, max_bytes=len(raw))
    outcome = dict(flags, events_path=path, events_sha256=stored.sha256)
    observations, complete = _historical_codex_observations(
        artifacts=ReadOnlyProtectedArtifactStore(tmp_path),
        attempt=_Attempt(
            "run", "attempt", "dispatch", "codex", "reviewer", "review", None, outcome
        ),
        diagnostics=[],
    )
    assert complete is expected
    assert observations[0].capture_complete is expected


@pytest.mark.parametrize(("field", "value"), [("ordinal", "2"), ("closed", "true")])
def test_late_publication_rejects_corrupt_partial_boundary(tmp_path, field, value):
    from ai_dev_loop.scheduler.application.contracts import (
        SchedulerEngineError,
        SchedulerEngineErrorKind,
    )
    from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

    store = SqliteSchedulerStore(tmp_path / "engine.sqlite3")
    middle = bound(2, vector(125, 35), closed=False)
    with store.begin_immediate() as conn:
        publish(conn, middle)
        publish(conn, bound(3, vector(161, 49)))
        original = list(conn.iterdump())
        conn.execute(
            """UPDATE scheduler_codex_usage_boundaries
               SET payload=json_set(payload, ?, json(?)) WHERE attempt_id='2'""",
            ("$." + field, value),
        )
    with pytest.raises(SchedulerEngineError) as error, store.begin_immediate() as conn:
        publish(conn, bound(1, vector(80, 20)))
    assert error.value.kind == SchedulerEngineErrorKind.CORRUPTION
    with store.begin_immediate() as conn:
        conn.execute(
            "UPDATE scheduler_codex_usage_boundaries SET payload=? WHERE attempt_id='2'",
            (middle.model_dump_json(),),
        )
        assert list(conn.iterdump()) == original
        assert selected(conn, "3")[1].contribution is None
