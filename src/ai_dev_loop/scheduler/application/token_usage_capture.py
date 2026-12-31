"""Best-effort publication of immutable token-usage observations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from ai_dev_loop.scheduler.application.codex_rollout import capture
from ai_dev_loop.scheduler.domain.codex_usage import session_key
from ai_dev_loop.scheduler.domain.token_usage import (
    CursorEventBatch,
    NormalizedUsage,
    ProviderNativeUsage,
    UsageObservationV1,
    cursor_event_union,
    cursor_extends,
    cursor_reasoning_fits,
    normalize_codex_usage,
    normalize_cursor_usage,
    usage_observation_id,
    usage_observation_rel,
)
from ai_dev_loop.scheduler.infrastructure.codex_usage import floor_before_attempt
from ai_dev_loop.scheduler.infrastructure.paths import DEFAULT_DB_FILENAME
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import (
    ProtectedArtifactError,
    ProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import CODEX_USAGE_SCHEMA_VERSION

MAX_USAGE_OBSERVATION_BYTES = 32 * 1024
MAX_USAGE_DIAGNOSTIC_BYTES = 4 * 1024


@dataclass(frozen=True)
class UsageCaptureResult:
    bindings: tuple[dict[str, str], ...] = ()
    diagnostics: tuple[str, ...] = ()
    completed_contributions: int = 0
    observed_contributions: int = 0
    contribution_complete: bool = False
    codex_scope: str | None = None
    session_key: str | None = None
    rollout: dict[str, object] = field(default_factory=dict)

    def outcome_fields(self) -> dict[str, object]:
        return {
            **(
                {"usage_counter_scope": self.codex_scope, "usage_session_key": self.session_key}
                if self.codex_scope is not None
                else {}
            ),
            **self.rollout,
            "usage_observations": list(self.bindings),
            "usage_diagnostics": list(self.diagnostics),
            "usage_capture": {
                "completed_contributions": self.completed_contributions,
                "observed_contributions": self.observed_contributions,
                "contribution_complete": self.contribution_complete,
            },
        }


@dataclass(frozen=True)
class CursorUsageEvent:
    """One provider-native per-turn usage contribution from the SDK stream."""

    offset: str
    ordinal: int
    usage: object


def _artifact_root_from_run_root(run_root: Path) -> Path:
    if run_root.parent.name != "runs":
        raise ValueError("run_root is not below the scheduler runs artifact directory")
    return run_root.parent.parent


def _ledger_path(state_root: Path, db_path: Path | None = None) -> Path | None:
    """Return only an authenticated ledger path. Never glob or follow substitutes."""
    candidate = Path(db_path) if db_path is not None else state_root / DEFAULT_DB_FILENAME
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return None
        resolved = candidate.resolve()
        if db_path is None:
            resolved.relative_to(state_root.resolve())
    except (OSError, ValueError):
        return None
    return resolved


def _authenticated_ledger(conn: sqlite3.Connection, attempt_id: str) -> bool:
    version = conn.execute("PRAGMA user_version").fetchone()
    if not version or int(version[0]) < CODEX_USAGE_SCHEMA_VERSION:
        return False
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    required = {
        "scheduler_attempts",
        "scheduler_codex_usage_active",
        "scheduler_codex_usage_boundaries",
        "scheduler_codex_usage_revisions",
    }
    if not required <= tables:
        return False
    row = conn.execute(
        "SELECT 1 FROM scheduler_attempts WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return row is not None


def _published_floor(
    run_root: Path, attempt_id: str, db_path: Path | None = None
) -> tuple[ProviderNativeUsage | None, ProviderNativeUsage | None, ProviderNativeUsage | None]:
    """Read the authenticated predecessor floor without migrating the ledger."""
    ledger = _ledger_path(_artifact_root_from_run_root(run_root).parent, db_path)
    if ledger is None:
        return None, None, None
    try:
        conn = sqlite3.connect(f"{ledger.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None, None, None
    try:
        if not _authenticated_ledger(conn, attempt_id):
            return None, None, None
        return floor_before_attempt(conn, attempt_id)
    except Exception:
        return None, None, None
    finally:
        conn.close()


def _publish_diagnostic(
    *,
    store: ProtectedArtifactStore,
    run_id: str,
    scheduler_attempt_id: str,
    publisher_attempt_id: str,
    code: str,
) -> str:
    key = hashlib.sha256(
        f"{scheduler_attempt_id}\0{publisher_attempt_id}\0{code}".encode()
    ).hexdigest()
    rel = f"usage/diagnostics/{key[:2]}/{key}.json"
    payload = json.dumps(
        {
            "schema_version": 1,
            "scheduler_attempt_id": scheduler_attempt_id,
            "publisher_attempt_id": publisher_attempt_id,
            "code": code,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    with suppress(Exception):
        store.publish_or_verify_bytes(run_id, rel, payload, max_bytes=MAX_USAGE_DIAGNOSTIC_BYTES)
    return code


def _publish_observation(
    *,
    run_root: Path,
    observation: UsageObservationV1,
) -> tuple[dict[str, str] | None, str | None]:
    store = ProtectedArtifactStore(_artifact_root_from_run_root(run_root))
    rel = usage_observation_rel(observation.observation_id)
    # Each SDK worker attests its own capture. Never authenticate a replay by
    # hashing an unrelated file already occupying the logical observation path.
    if (
        observation.provider == "cursor"
        and observation.publisher_attempt_id != observation.scheduler_attempt_id
        and observation.publisher_attempt_id in observation.source_artifact_path.split("/")
        and (run_root / rel).exists()
    ):
        revision = hashlib.sha256(observation.model_dump_json().encode()).hexdigest()
        rel = f"usage/revisions/{revision[:2]}/{revision}.json"
    payload = observation.model_dump_json(exclude_none=False).encode()
    try:
        stored = store.publish_or_verify_bytes(
            observation.run_id,
            rel,
            payload,
            max_bytes=MAX_USAGE_OBSERVATION_BYTES,
        )
        return {"path": stored.relative_path, "sha256": stored.sha256}, None
    except ProtectedArtifactError:
        # An exact replay of the original source must match independently
        # reconstructed bytes, including its publisher and source digest.
        if observation.provider == "cursor" and rel == usage_observation_rel(
            observation.observation_id
        ):
            original = observation.model_copy(
                update={"publisher_attempt_id": observation.scheduler_attempt_id}
            )
            expected = hashlib.sha256(original.model_dump_json().encode()).hexdigest()
            with suppress(ProtectedArtifactError, OSError):
                store.read_verified_bytes(observation.run_id, rel, expected_sha256=expected)
                return {"path": rel, "sha256": expected}, None
        code = _publish_diagnostic(
            store=store,
            run_id=observation.run_id,
            scheduler_attempt_id=observation.scheduler_attempt_id,
            publisher_attempt_id=observation.publisher_attempt_id,
            code="conflicting_usage_observation",
        )
        return None, code


def capture_cursor_usage_safely(
    *,
    run_root: Path,
    run_id: str,
    role: Literal["implementer"] = "implementer",
    stage: Literal["initial", "correction"],
    scheduler_attempt_id: str,
    publisher_attempt_id: str,
    source_dispatch_id: str,
    native_run_id: str,
    source_artifact_path: str,
    source_artifact_sha256: str,
    usage: object,
    capture_complete: bool,
) -> UsageCaptureResult:
    return capture_cursor_usage_evidence_safely(
        run_root=run_root,
        run_id=run_id,
        role=role,
        stage=stage,
        scheduler_attempt_id=scheduler_attempt_id,
        publisher_attempt_id=publisher_attempt_id,
        source_dispatch_id=source_dispatch_id,
        native_run_id=native_run_id,
        source_artifact_path=source_artifact_path,
        source_artifact_sha256=source_artifact_sha256,
        cumulative_usages=(usage,),
        capture_complete=capture_complete,
    )


def _reconcile_cursor_usage(
    aggregate: tuple[ProviderNativeUsage, NormalizedUsage],
    cumulative: tuple[ProviderNativeUsage, NormalizedUsage],
) -> tuple[tuple[ProviderNativeUsage, NormalizedUsage], bool]:
    required = (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_tokens",
    )
    if any(getattr(aggregate[0], name) != getattr(cumulative[0], name) for name in required):
        if cursor_extends(aggregate[0], cumulative[0]):
            return cumulative, True
        return aggregate, False
    aggregate_reasoning = aggregate[0].reasoning_tokens
    cumulative_reasoning = cumulative[0].reasoning_tokens
    if (
        aggregate_reasoning is not None
        and cumulative_reasoning is not None
        and aggregate_reasoning != cumulative_reasoning
    ):
        return aggregate, False
    reasoning = aggregate_reasoning if aggregate_reasoning is not None else cumulative_reasoning
    reconciled = {name: getattr(aggregate[0], name) for name in required}
    reconciled["reasoning_tokens"] = reasoning
    return normalize_cursor_usage(reconciled, recorded=True), True


def _publish_cursor_observation(
    *,
    run_root: Path,
    run_id: str,
    role: Literal["implementer"],
    stage: Literal["initial", "correction"],
    scheduler_attempt_id: str,
    publisher_attempt_id: str,
    source_dispatch_id: str,
    native_run_id: str,
    source_artifact_path: str,
    source_artifact_sha256: str,
    usage: tuple[ProviderNativeUsage, NormalizedUsage],
    source_event_offsets: tuple[str, ...],
    contribution_count: int,
    contribution_complete: bool,
    diagnostics: list[str],
) -> UsageCaptureResult:
    binding: dict[str, str] | None = None
    try:
        observation = UsageObservationV1(
            observation_id=usage_observation_id(
                provider="cursor",
                role=role,
                scheduler_attempt_id=scheduler_attempt_id,
                native_key=native_run_id,
            ),
            run_id=run_id,
            provider="cursor",
            role=role,
            stage=stage,
            scheduler_attempt_id=scheduler_attempt_id,
            publisher_attempt_id=publisher_attempt_id,
            source_dispatch_id=source_dispatch_id,
            native_key=native_run_id,
            source_artifact_path=source_artifact_path,
            source_artifact_sha256=source_artifact_sha256,
            source_format="cursor-sdk-usage-reconciled-v1",
            source_event_ordinal=1,
            source_event_offsets=source_event_offsets,
            capture_complete=contribution_complete,
            availability="known" if contribution_complete else "partial",
            native=usage[0],
            normalized=usage[1],
        )
        binding, diagnostic = _publish_observation(run_root=run_root, observation=observation)
        if diagnostic is not None:
            diagnostics.append(diagnostic)
    except Exception:
        diagnostics.append(
            _publish_diagnostic(
                store=ProtectedArtifactStore(_artifact_root_from_run_root(run_root)),
                run_id=run_id,
                scheduler_attempt_id=scheduler_attempt_id,
                publisher_attempt_id=publisher_attempt_id,
                code="cursor_usage_publication_failed",
            )
        )
    return UsageCaptureResult(
        bindings=() if binding is None else (binding,),
        diagnostics=tuple(diagnostics),
        completed_contributions=contribution_count,
        observed_contributions=contribution_count if binding is not None else 0,
        contribution_complete=contribution_complete and binding is not None,
    )


def validated_cursor_totals(
    cumulative_usages: tuple[object, ...], *, recorded: bool = False
) -> tuple[list[tuple[ProviderNativeUsage, NormalizedUsage]], bool]:
    """Use identical validation for capture and authenticated metadata replay."""
    invalid_evidence = False
    cumulative: list[tuple[ProviderNativeUsage, NormalizedUsage]] = []
    for usage in cumulative_usages:
        try:
            cumulative_candidate = normalize_cursor_usage(usage, recorded=recorded)
        except ValueError:
            invalid_evidence = True
            continue
        if cumulative and cumulative[0][0].total_tokens == cumulative_candidate[0].total_tokens:
            merged, compatible = _reconcile_cursor_usage(cumulative[0], cumulative_candidate)
            if compatible:
                cumulative[0] = merged
                continue
        if cumulative_candidate not in cumulative:
            cumulative.append(cumulative_candidate)

    return cumulative, invalid_evidence


def capture_cursor_usage_evidence_safely(
    *,
    run_root: Path,
    run_id: str,
    role: Literal["implementer"] = "implementer",
    stage: Literal["initial", "correction"],
    scheduler_attempt_id: str,
    publisher_attempt_id: str,
    source_dispatch_id: str,
    native_run_id: str,
    source_artifact_path: str,
    source_artifact_sha256: str,
    stream_usages: tuple[CursorUsageEvent, ...] = (),
    cumulative_usages: tuple[object, ...] = (),
    capture_complete: bool,
) -> UsageCaptureResult:
    """Reconcile distinct stream turns with cumulative result/replay evidence."""

    store = ProtectedArtifactStore(_artifact_root_from_run_root(run_root))
    diagnostics: list[str] = []
    invalid_evidence = False
    batch = CursorEventBatch()
    ordinals: dict[str, int] = {}
    for event in stream_usages:
        if not event.offset or len(event.offset) > 512 or event.ordinal < 1:
            invalid_evidence = True
            continue
        batch.add(event.offset, event.usage)
        ordinals.setdefault(event.offset, event.ordinal)

    parts = batch.parts
    invalid_evidence |= batch.invalid
    cumulative, invalid_cumulative = validated_cursor_totals(cumulative_usages)
    invalid_evidence |= invalid_cumulative
    events = tuple(sorted(parts, key=lambda key: (ordinals[key], key)))
    conflicting_totals = len(cumulative) > 1
    if (batch.conflict or conflicting_totals) and not events:
        code = _publish_diagnostic(
            store=store,
            run_id=run_id,
            scheduler_attempt_id=scheduler_attempt_id,
            publisher_attempt_id=publisher_attempt_id,
            code="conflicting_cursor_usage_evidence",
        )
        return UsageCaptureResult(
            diagnostics=(code,),
            completed_contributions=len(events),
            contribution_complete=False,
        )

    cumulative_usage = cumulative[0] if len(cumulative) == 1 and not batch.conflict else None
    aggregate = cursor_event_union({}, parts)[1:] if events else None
    reconciled_usage: tuple[ProviderNativeUsage, NormalizedUsage] | None
    if aggregate is not None and cumulative_usage is not None:
        if cursor_reasoning_fits(parts, cumulative_usage[0]):
            reconciled_usage, cumulative_matches = _reconcile_cursor_usage(
                aggregate, cumulative_usage
            )
        else:
            reconciled_usage, cumulative_matches = aggregate, False
    else:
        reconciled_usage = aggregate if aggregate is not None else cumulative_usage
        cumulative_matches = False
    if (
        batch.conflict
        or conflicting_totals
        or (aggregate is not None and cumulative_usage is not None and not cumulative_matches)
    ):
        diagnostics.append(
            _publish_diagnostic(
                store=store,
                run_id=run_id,
                scheduler_attempt_id=scheduler_attempt_id,
                publisher_attempt_id=publisher_attempt_id,
                code="conflicting_cursor_usage_evidence",
            )
        )
    if events and capture_complete and not cumulative:
        diagnostics.append(
            _publish_diagnostic(
                store=store,
                run_id=run_id,
                scheduler_attempt_id=scheduler_attempt_id,
                publisher_attempt_id=publisher_attempt_id,
                code="missing_cursor_cumulative_usage",
            )
        )
    if not events and cumulative_usage is None:
        code = _publish_diagnostic(
            store=store,
            run_id=run_id,
            scheduler_attempt_id=scheduler_attempt_id,
            publisher_attempt_id=publisher_attempt_id,
            code=(
                "missing_cursor_usage"
                if not stream_usages and not cumulative_usages
                else "invalid_cursor_usage"
            ),
        )
        diagnostics.append(code)
    if invalid_evidence:
        diagnostics.append(
            _publish_diagnostic(
                store=store,
                run_id=run_id,
                scheduler_attempt_id=scheduler_attempt_id,
                publisher_attempt_id=publisher_attempt_id,
                code="invalid_cursor_usage_evidence",
            )
        )
    if reconciled_usage is None:
        return UsageCaptureResult(diagnostics=tuple(diagnostics), contribution_complete=False)
    contribution_complete = (
        capture_complete
        and not invalid_evidence
        and ((bool(events) and cumulative_matches) or (not events and cumulative_usage is not None))
    )
    return _publish_cursor_observation(
        run_root=run_root,
        run_id=run_id,
        role=role,
        stage=stage,
        scheduler_attempt_id=scheduler_attempt_id,
        publisher_attempt_id=publisher_attempt_id,
        source_dispatch_id=source_dispatch_id,
        native_run_id=native_run_id,
        source_artifact_path=source_artifact_path,
        source_artifact_sha256=source_artifact_sha256,
        usage=reconciled_usage,
        source_event_offsets=events,
        contribution_count=len(events) if events else 1,
        contribution_complete=contribution_complete,
        diagnostics=diagnostics,
    )


def capture_codex_usage_safely(
    *,
    run_root: Path,
    run_id: str,
    role: Literal["implementer", "reviewer"],
    stage: Literal["initial", "correction", "review"],
    scheduler_attempt_id: str,
    publisher_attempt_id: str,
    source_dispatch_id: str,
    source_artifact_path: str,
    source_artifact_sha256: str,
    capture_complete: bool,
    session_id: str | None = None,
    invocation: dict[str, object] | None = None,
    start: datetime | None = None,
    stop: datetime | None = None,
    db_path: Path | None = None,
) -> UsageCaptureResult:
    bindings: list[dict[str, str]] = []
    diagnostics: list[str] = []
    store = ProtectedArtifactStore(_artifact_root_from_run_root(run_root))
    try:
        data = (run_root / source_artifact_path).read_text(encoding="utf-8")
    except Exception:
        code = _publish_diagnostic(
            store=store,
            run_id=run_id,
            scheduler_attempt_id=scheduler_attempt_id,
            publisher_attempt_id=publisher_attempt_id,
            code="codex_usage_source_unavailable",
        )
        return UsageCaptureResult(diagnostics=(code,), contribution_complete=False)
    turns: set[str] = set()
    started = 0
    scopes: set[str] = set()
    identity_ok = bool(session_id)
    completed_ordinal = 0
    valid: list[tuple[int, ProviderNativeUsage, NormalizedUsage]] = []
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started" or "thread_id" in event:
            identity_ok &= event.get("thread_id") == session_id
        if event.get("type") == "turn.started":
            started += 1
        if (
            event.get("type") in ("turn.started", "turn.completed", "turn.failed")
            and "turn_id" in event
        ):
            turns.add(str(event["turn_id"]))
        if event.get("type") != "turn.completed":
            continue
        # Current exec JSONL reports a session snapshot. Independent turn
        # formats must identify themselves explicitly, never by magnitude.
        scope = event.get("usage_scope", "session")
        scopes.add(scope if scope in ("session", "turn") else "unverified")
        completed_ordinal += 1
        usage = event.get("usage")
        if usage is None:
            diagnostics.append(
                _publish_diagnostic(
                    store=store,
                    run_id=run_id,
                    scheduler_attempt_id=scheduler_attempt_id,
                    publisher_attempt_id=publisher_attempt_id,
                    code=f"missing_codex_usage_turn_{completed_ordinal}",
                )
            )
            continue
        try:
            native, normalized = normalize_codex_usage(usage)
            valid.append((completed_ordinal, native, normalized))
        except Exception:
            diagnostics.append(
                _publish_diagnostic(
                    store=store,
                    run_id=run_id,
                    scheduler_attempt_id=scheduler_attempt_id,
                    publisher_attempt_id=publisher_attempt_id,
                    code=f"invalid_codex_usage_turn_{completed_ordinal}",
                )
            )
    contribution_complete = (
        capture_complete and completed_ordinal > 0 and completed_ordinal == len(valid)
    )
    for ordinal, native, normalized in valid:
        try:
            native_key = str(ordinal)
            observation_id = usage_observation_id(
                provider="codex",
                role=role,
                scheduler_attempt_id=scheduler_attempt_id,
                native_key=native_key,
            )
            observation = UsageObservationV1(
                observation_id=observation_id,
                run_id=run_id,
                provider="codex",
                role=role,
                stage=stage,
                scheduler_attempt_id=scheduler_attempt_id,
                publisher_attempt_id=publisher_attempt_id,
                source_dispatch_id=source_dispatch_id,
                native_key=native_key,
                source_artifact_path=source_artifact_path,
                source_artifact_sha256=source_artifact_sha256,
                source_format="codex-exec-jsonl-v1",
                source_event_ordinal=ordinal,
                capture_complete=contribution_complete,
                availability="known" if contribution_complete else "partial",
                native=native,
                normalized=normalized,
            )
            binding, diagnostic = _publish_observation(run_root=run_root, observation=observation)
            if binding is not None:
                bindings.append(binding)
            if diagnostic is not None:
                diagnostics.append(diagnostic)
        except Exception:
            diagnostics.append(
                _publish_diagnostic(
                    store=store,
                    run_id=run_id,
                    scheduler_attempt_id=scheduler_attempt_id,
                    publisher_attempt_id=publisher_attempt_id,
                    code=f"codex_usage_publication_failed_turn_{ordinal}",
                )
            )
    floor, origin, stdout_close = _published_floor(run_root, scheduler_attempt_id, db_path=db_path)
    return UsageCaptureResult(
        bindings=tuple(bindings),
        diagnostics=tuple(diagnostics),
        rollout=capture(
            invocation,
            session_id,
            start=start,
            stop=stop,
            turn=next(iter(turns), None) if len(turns) == 1 else None,
            ambiguous_turn=started > 1 or len(turns) > 1,
            has_stdout=bool(valid),
            stdout_endpoint=valid[-1][1] if valid and scopes == {"session"} else None,
            floor=floor if isinstance(floor, ProviderNativeUsage) else None,
            origin=origin if isinstance(origin, ProviderNativeUsage) else None,
            stdout_close=stdout_close if isinstance(stdout_close, ProviderNativeUsage) else None,
        )
        if invocation and identity_ok and scopes <= {"session", "turn"}
        else {},
        codex_scope=next(iter(scopes)) if len(scopes) == 1 else "unverified",
        session_key=session_key(session_id) if identity_ok and session_id else None,
        completed_contributions=completed_ordinal,
        observed_contributions=len(bindings),
        contribution_complete=contribution_complete and len(bindings) == len(valid),
    )
