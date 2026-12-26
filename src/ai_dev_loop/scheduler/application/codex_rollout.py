"""Read only the exact session's bounded local rollout during dispatch/settlement."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from ai_dev_loop.scheduler.application.codex_subprocess_env import sanitize_codex_subprocess_env
from ai_dev_loop.scheduler.domain.codex_usage import (
    RolloutClosure,
    RolloutInterval,
    RolloutPrefix,
    difference,
    endpoint,
    merge_snapshot,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage, normalize_codex_usage

if TYPE_CHECKING:
    from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

_MAX_BYTES = 64 * 1024 * 1024
_MAX_RECORDS = 100_000
_MAX_ENTRIES = 20_000
_SECONDS = 2.0
_DIR = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError


def _owned(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("unsafe ownership")
    return info


def _rollout_fd(stack: ExitStack, sid: str, deadline: float) -> int:
    if str(UUID(sid)) != sid:
        raise ValueError("invalid session")
    home = Path(sanitize_codex_subprocess_env().get("CODEX_HOME") or Path.home() / ".codex")
    if not home.is_absolute() or ".." in home.parts or home.is_relative_to("/mnt"):
        raise ValueError("unsafe root")
    parent = os.open("/", _DIR)
    stack.callback(os.close, parent)
    for part in home.parts[1:]:
        parent = os.open(part, _DIR, dir_fd=parent)
        stack.callback(os.close, parent)
    if _owned(parent).st_mode & 0o077:
        raise ValueError("public root")
    sessions = os.open("sessions", _DIR, dir_fd=parent)
    stack.callback(os.close, sessions)
    remaining = _MAX_ENTRIES
    found = None

    def visit(folder: int, depth: int) -> None:
        nonlocal remaining, found
        _owned(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                _check(deadline)
                remaining -= 1
                if remaining < 0:
                    raise TimeoutError
                if depth < 3 and re.fullmatch(
                    r"[0-9]{4}" if depth == 0 else r"[0-9]{2}", entry.name
                ):
                    child = os.open(entry.name, _DIR, dir_fd=folder)
                    try:
                        visit(child, depth + 1)
                    finally:
                        os.close(child)
                elif entry.name.startswith("rollout-") and entry.name.endswith(f"-{sid}.jsonl"):
                    if found is not None:
                        raise ValueError("ambiguous session")
                    found = os.open(
                        entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
                    )
                    stack.callback(os.close, found)
                    info = _owned(found)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("unsafe source")

    visit(sessions, 0)
    if found is None:
        raise FileNotFoundError
    return found


def _prefix(fd: int, deadline: float, size: int, *, allow_tail: bool = False) -> RolloutPrefix:
    if size > _MAX_BYTES:
        raise TimeoutError
    if not size or (not allow_tail and os.pread(fd, 1, size - 1) != b"\n"):
        raise ValueError("incomplete prefix")
    digest = hashlib.sha256()
    offset = 0
    while offset < size:
        _check(deadline)
        chunk = os.pread(fd, min(128 * 1024, size - offset), offset)
        if not chunk:
            raise ValueError("truncated prefix")
        digest.update(chunk)
        offset += len(chunk)
    return RolloutPrefix(size=size, sha256=digest.hexdigest())


def _lines(fd: int, prefix: RolloutPrefix, deadline: float) -> Iterator[bytes]:
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb", closefd=False) as stream:
        for _ in range(_MAX_RECORDS):
            _check(deadline)
            line = stream.readline(4 * 1024 * 1024 + 1)
            if not line:
                break
            if len(line) > 4 * 1024 * 1024:
                raise TimeoutError
            digest.update(line)
            if line.endswith(b"\n"):
                yield line
        else:
            if stream.read(1):
                raise TimeoutError
    if digest.hexdigest() != prefix.sha256 or os.fstat(fd).st_size != prefix.size:
        raise ValueError("unstable source")


def _verify_source(stack: ExitStack, sid: str, deadline: float, prefix: RolloutPrefix) -> None:
    verified = _rollout_fd(stack, sid, deadline)
    if _prefix(verified, deadline, os.fstat(verified).st_size, allow_tail=True) != prefix:
        raise ValueError("rollout changed")
    _check(deadline)


def anchor(invocation: dict[str, object], store: SqliteSchedulerStore | None = None) -> None:
    """Freeze the pre-dispatch prefix inside the scheduler's launch intent."""
    sid = invocation.get("reviewer_session_id") or invocation.get("session_id")
    if isinstance(sid, str) and sid:
        try:
            deadline = time.monotonic() + _SECONDS
            prior = None
            confirmed = None
            if store is not None:
                from ai_dev_loop.scheduler.infrastructure.codex_usage import last_rollout_boundary

                with store.begin_read() as conn:
                    selection = last_rollout_boundary(conn, session_key(sid))
                if selection:
                    boundary, revision = selection
                    window = boundary.rollout or boundary.fallback_task
                    prior = window.prefix if window else None
                    role = "reviewer" if invocation.get("reviewer_session_id") else "implementer"
                    if (
                        boundary.fallback_task
                        and boundary.role == role
                        and boundary.session_key == session_key(sid)
                        and revision.coverage == "complete"
                        and boundary.value
                    ):
                        confirmed = (boundary.fallback_task.turn_key, boundary.value.model_dump())
            with ExitStack() as stack:
                fd = _rollout_fd(stack, sid, deadline)
                prefix = _prefix(fd, deadline, os.fstat(fd).st_size, allow_tail=True)
                if prior and (
                    prior.size > prefix.size or _prefix(fd, deadline, prior.size) != prior
                ):
                    raise ValueError("rewritten prior rollout")
                if os.fstat(fd).st_size != prefix.size:
                    raise ValueError("unstable source")
                scan = _CaptureWindow(worker_timed=False)
                incomplete = os.pread(fd, 1, prefix.size - 1) != b"\n"
                # Check the launch prefix independently. A malformed suffix or
                # ambiguous stdout cannot erase work already observed here.
                now = datetime.now(UTC)
                gap = False
                try:
                    baseline = _interval(
                        _lines(fd, prefix, deadline),
                        prefix,
                        prior=prefix,
                        window=scan,
                        sid=sid,
                        model=str(invocation.get("review_model") or invocation.get("model")),
                        start=now,
                        stop=now,
                        turn=None,
                        confirmed_turn=confirmed[0] if confirmed else None,
                        confirmed_value=confirmed[1] if confirmed else None,
                    )
                except (_GlobalGap, _AttributionGap):
                    gap = True
                    baseline = None
                _verify_source(stack, sid, deadline, prefix)
                if gap:
                    invocation["usage_prefix_gap"] = True
                elif isinstance(baseline, tuple) and baseline[0] is not None:
                    invocation["usage_prefix_base"] = baseline[0].model_dump()
                # An incomplete launch prefix may veto session subtraction,
                # but cannot authenticate the start of a new local interval.
                if not incomplete and not scan.malformed:
                    invocation["usage_prefix"] = prefix.model_dump()
                    if confirmed:
                        invocation["usage_closed_turn"], invocation["usage_closed_value"] = (
                            confirmed
                        )
        except Exception:
            return
    invocation["usage_window_start"] = datetime.now(UTC).isoformat()


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("naive timestamp")
    return stamp


_FIELDS = {
    "type",
    "timestamp",
    "turn_id",
    "session_id",
    "thread_id",
    "id",
    "payload",
    "model",
    "info",
    "total_token_usage",
    "last_token_usage",
    *ProviderNativeUsage.model_fields,
}


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous JSON")
    return {k: v for k, v in result.items() if k in _FIELDS}


def _usage(raw: object) -> ProviderNativeUsage:
    try:
        native, _ = normalize_codex_usage(raw)
        return endpoint([native], "session")
    except ValueError as exc:
        raise _AttributionGap from exc


class _AttributionGap(ValueError):
    """The session total cannot establish the contribution of this task."""


def _checked_difference(
    current: ProviderNativeUsage, previous: ProviderNativeUsage
) -> ProviderNativeUsage:
    try:
        return difference(current, previous)
    except ValueError as exc:
        raise _AttributionGap from exc


def _checked_snapshot(
    previous: ProviderNativeUsage, current: ProviderNativeUsage
) -> ProviderNativeUsage:
    try:
        return merge_snapshot(previous, current)
    except ValueError as exc:
        raise _AttributionGap from exc


class _GlobalGap(ValueError):
    """A session snapshot includes unrelated activity with no measured task delta."""


@dataclass
class _CaptureWindow:
    worker_timed: bool
    malformed: bool = False


def _interval(
    lines: Iterator[bytes],
    prefix: RolloutPrefix,
    *,
    prior: RolloutPrefix | None,
    sid: str,
    model: str,
    start: datetime,
    stop: datetime,
    turn: str | None,
    confirmed_turn: object,
    confirmed_value: object,
    window: _CaptureWindow,
) -> RolloutInterval | tuple[ProviderNativeUsage | None, RolloutClosure | None]:
    active = target = None
    historical = False
    trailing = False
    seen: set[str] = set()
    before = current = minimum = first_local = None
    completed = closed = False
    offset = 0
    count = 0
    timestamp = None
    measured = False
    global_update = False
    advanced_after_global = False
    for ordinal, line in enumerate(lines, 1):
        old = prior is not None and offset < prior.size
        offset += len(line)
        try:
            record = json.loads(line, object_pairs_hook=_unique)
            kind = record["type"]
            payload = record["payload"]
            if not isinstance(kind, str) or not isinstance(payload, dict):
                raise ValueError("invalid rollout record")
            if ordinal == 1:
                if kind != "session_meta" or payload["id"] != sid:
                    raise ValueError("wrong session")
                continue
            if kind == "session_meta":
                raise ValueError("duplicate session")
            if kind not in ("event_msg", "turn_context"):
                continue
            event = payload["type"] if kind == "event_msg" else kind
            if event not in (
                "task_started",
                "task_complete",
                "turn_aborted",
                "token_count",
                "turn_context",
            ):
                continue
            at = _instant(record.get("timestamp"))
            for source in (record, payload):
                if any(source.get(key, sid) != sid for key in ("session_id", "thread_id")):
                    raise ValueError("foreign session")
            if timestamp and at < timestamp:
                raise ValueError("out of order")
            timestamp = at
            task = payload.get("turn_id")
            if not active and event not in ("task_started", "token_count"):
                raise ValueError("unbound event")
            if event in ("task_complete", "turn_aborted") and task is None:
                raise ValueError("missing end identity")
            if event == "token_count" and payload.get("info") is not None:
                counters = payload["info"]
                if not isinstance(counters, dict) or "total_token_usage" not in counters:
                    raise ValueError("missing total usage")
            if (old and at > start and (active or event == "task_started")) or (
                not old and active and event != "task_started" and not start <= at <= stop
            ):
                raise ValueError("outside window")
        except (ValueError, KeyError, TypeError, RecursionError):
            # Stop interpreting records, but finish the bounded read and
            # verify its digest. Only earlier records can refute attribution.
            window.malformed = True
            for _ in lines:
                pass
            break
        if event == "task_started":
            if active and historical:
                # An unfinished task wholly in the frozen prefix cannot supply
                # the next baseline. Require a distinct authenticated successor.
                if not old and task != turn:
                    raise _AttributionGap
                current = active = None
            if active or not isinstance(task, str) or not task or len(task) > 256 or task in seen:
                raise _AttributionGap
            seen.add(task)
            measured = False
            active = task
            historical = old
            if old:
                global_update = False
            elif target and closed and count:
                # Only a fully empty trailing task leaves a unique measured
                # interval. Never let ambiguity fall back to session stdout.
                trailing = True
            else:
                if target or not start <= at <= stop or (turn and turn != task):
                    raise _AttributionGap
                target = task
                before = current
                if prior is None and not global_update:
                    before = _usage(
                        dict(
                            input_tokens=0,
                            output_tokens=0,
                            total_tokens=0,
                            cached_input_tokens=0,
                            cache_write_input_tokens=0,
                            reasoning_output_tokens=0,
                        )
                    )
        if trailing:
            if (
                not active
                or not start <= at <= stop
                or task not in (None, active)
                or (event == "token_count" and payload.get("info") is not None)
            ):
                raise _AttributionGap
            if event in ("task_complete", "turn_aborted"):
                if task != active:
                    raise _AttributionGap
                active = None
            continue
        if not active:
            # A later global snapshot cannot move a measured task endpoint.
            # Without a local measurement, check for competing consumption
            # until the worker stops, including after task_complete.
            if count or payload.get("info") is None or (target and at > stop):
                continue
            external = _usage(payload["info"]["total_token_usage"])
            baseline = current or before
            if baseline is None and prior is None:
                # Fresh sessions start at a verified zero origin. Compatible
                # zero quota notices are not competing global consumption.
                baseline = _usage(
                    dict(
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        cached_input_tokens=0,
                        cache_write_input_tokens=0,
                        reasoning_output_tokens=0,
                    )
                )
            if baseline is not None:
                delta = _checked_difference(external, baseline)
                if not (delta.input_tokens or delta.output_tokens):
                    current = _checked_snapshot(baseline, external)
                    continue
            current = external
            global_update = True
            continue
        if task is not None and task != active:
            raise _AttributionGap
        if not old and active != target:
            raise _AttributionGap
        if not old and payload.get("model", model) != model:
            # A foreign task can be identified before its first counter.
            raise _AttributionGap
        if event in ("task_complete", "turn_aborted"):
            if old and not measured:
                # Only the exact closed task in the digest-verified prefix
                # can inherit its authenticated stdout endpoint. A later
                # unmeasured task breaks continuity again.
                current = (
                    ProviderNativeUsage.model_validate(confirmed_value)
                    if event == "task_complete" and session_key(active) == confirmed_turn
                    else None
                )
            closed = not old
            completed = event == "task_complete"
            active = None
        elif event == "token_count" and payload.get("info") is not None:
            info = payload["info"]
            value = _usage(info["total_token_usage"])
            last = (
                _usage(info["last_token_usage"])
                if info.get("last_token_usage") is not None
                else None
            )
            previous = current if current is not None else before
            if previous is not None:
                delta = _checked_difference(value, previous)
                if measured and not (delta.input_tokens or delta.output_tokens):
                    value = _checked_snapshot(previous, value)
                    if minimum == previous:
                        minimum = value
                    if not old and first_local == previous:
                        first_local = value
                if global_update and not measured:
                    advanced_after_global = bool(delta.input_tokens or delta.output_tokens)
                    if not last or not (last.input_tokens or last.output_tokens):
                        before = None
                    else:
                        # Only the final increment corroborated by this task is certain.
                        before = _checked_difference(value, last)
                if last and (delta.input_tokens or delta.output_tokens):
                    _checked_difference(delta, last)
                if (
                    not measured
                    and not (delta.input_tokens or delta.output_tokens)
                    and last
                    and (last.input_tokens or last.output_tokens)
                ):
                    # Repeated quota snapshot carries the previous task's last usage.
                    continue
            measured = True
            if not old:
                count += 1
                if count == 1:
                    first_local = value
                    if before is None:
                        minimum = value
            current = value
    if trailing and active:
        raise _AttributionGap
    closed_after_gap = closed and completed and (before is None or global_update)
    # Only an advancing, explicitly identified close inside the worker
    # window can anchor the successor after an unmeasured global gap.
    verified_close = (
        window.worker_timed
        and prior is not None
        and target is not None
        and target == turn
        and closed_after_gap
        and advanced_after_global
        and not trailing
    )
    if global_update and (
        not count or (before is None and minimum == current and not verified_close)
    ):
        raise _GlobalGap
    if (
        target
        and prior
        and before is None
        and (minimum is None or (minimum == current and not closed_after_gap))
    ):
        raise _AttributionGap
    if not prior and not count and target and closed and completed and turn == target:
        return None, RolloutClosure(turn_key=session_key(target), prior=None, prefix=prefix)
    if prior and not count:
        # Even with no new markers the launch prefix may prove unrelated
        # work. Contrast its endpoint with the scheduler baseline.
        if not target:
            if active or (seen and current is None):
                raise _AttributionGap
            # A session header alone still freezes a valid launch position.
            # Without a baseline only in-task differences can be measured.
            return current, None
        elif before is not None:
            closure = None
            if closed and completed and turn == target:
                closure = RolloutClosure(turn_key=session_key(target), prior=prior, prefix=prefix)
            return before, closure
    if not count or not current or not target:
        raise ValueError("missing counters")
    base = before or minimum
    if base is None or (
        not before
        and not closed_after_gap
        and base.input_tokens == current.input_tokens
        and base.output_tokens == current.output_tokens
    ):
        if global_update:
            raise _GlobalGap
        raise _AttributionGap
    return RolloutInterval(
        session_key=session_key(sid),
        turn_key=session_key(target),
        prefix=prefix,
        prior=prior,
        start=start.isoformat(),
        stop=stop.isoformat(),
        count=count,
        first_local=first_local if count > 1 else None,
        base=base,
        end=current,
        complete=closed and before is not None and not global_update,
        closed_after_gap=True if closed_after_gap else None,
    )


def capture(
    invocation: dict[str, object],
    sid: str | None,
    *,
    start: datetime | None = None,
    stop: datetime | None = None,
    turn: str | None = None,
    has_stdout: bool = False,
    ambiguous_turn: bool = False,
    stdout_endpoint: ProviderNativeUsage | None = None,
) -> dict[str, object]:
    if not sid or not invocation.get("usage_window_start"):
        return {}
    try:
        deadline = time.monotonic() + _SECONDS
        expected = invocation.get("reviewer_session_id") or invocation.get("session_id")
        prior = None
        if expected:
            if expected != sid:
                raise ValueError("wrong session")
            prior = RolloutPrefix.model_validate(invocation["usage_prefix"])
        since = _instant(invocation["usage_window_start"])
        end = stop or datetime.now(UTC)
        with ExitStack() as stack:
            fd = _rollout_fd(stack, sid, deadline)
            prefix = _prefix(fd, deadline, os.fstat(fd).st_size, allow_tail=True)
            incomplete = os.pread(fd, 1, prefix.size - 1) != b"\n"
            if prior and (prior.size > prefix.size or _prefix(fd, deadline, prior.size) != prior):
                raise ValueError("unstable launch prefix")
            # Complete records can disprove attribution even if the final
            # record is incomplete or stdout has multiple starts. Recheck
            # the same file before using either positive or negative evidence.
            window = _CaptureWindow(worker_timed=start is not None and stop is not None)
            try:
                result = _interval(
                    _lines(fd, prefix, deadline),
                    prefix,
                    window=window,
                    prior=prior,
                    sid=sid,
                    model=str(invocation.get("review_model") or invocation["model"]),
                    start=max(start or since, since),
                    stop=end,
                    turn=turn,
                    confirmed_turn=invocation.get("usage_closed_turn"),
                    confirmed_value=invocation.get("usage_closed_value"),
                )
            except (_AttributionGap, _GlobalGap) as exc:
                result = None
                gap = (
                    "codex_rollout_global_gap"
                    if isinstance(exc, _GlobalGap)
                    else "codex_rollout_attribution_gap"
                )
            _verify_source(stack, sid, deadline, prefix)
        if result is None:
            return {"usage_rollout_error": gap}
        if incomplete or ambiguous_turn or window.malformed:
            # A rejected interval cannot authorize an increment. Its complete,
            # stable records can still refute the session stdout fallback.
            if isinstance(result, tuple) and has_stdout and result[0] is not None:
                return {"usage_rollout_base": result[0].model_dump(mode="json")}
            if isinstance(result, RolloutInterval) and stdout_endpoint is not None:
                if not result.complete:
                    return {"usage_rollout_error": "codex_rollout_attribution_gap"}
                try:
                    merge_snapshot(result.end, stdout_endpoint)
                except ValueError:
                    return {"usage_rollout_error": "codex_rollout_conflict"}
            return {"usage_rollout_error": "codex_rollout_unverified"}
        if isinstance(result, tuple):
            if has_stdout:
                base, closure = result
                evidence: dict[str, object] = {}
                if base:
                    evidence["usage_rollout_base"] = base.model_dump(mode="json")
                if closure:
                    evidence["usage_fallback_task"] = closure.model_dump(mode="json")
                return evidence
            return {"usage_rollout_error": "codex_rollout_unverified"}
        return {"usage_rollout": result.model_dump(mode="json")}
    except FileNotFoundError:
        return {}
    except TimeoutError:
        return {"usage_rollout_error": "codex_rollout_budget"}
    except Exception:
        return {"usage_rollout_error": "codex_rollout_unverified"}
