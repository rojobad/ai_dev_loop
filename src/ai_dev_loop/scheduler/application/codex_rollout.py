"""Read only the exact session's bounded local rollout during dispatch/settlement."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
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
_UNSAFE_MARKERS = (
    "unsafe",
    "public root",
    "ownership",
    "invalid session",
)
_CORRUPT_MARKERS = (
    "incomplete",
    "truncated",
    "ambiguous JSON",
    "invalid rollout",
    "wrong session",
    "duplicate session",
    "out of order",
    "unbound event",
    "missing total",
    "missing end identity",
    "foreign session",
    "outside window",
)


def classify_rollout_failure(exc: BaseException) -> str:
    """Map a confined-reader failure to a bounded public diagnostic."""
    if isinstance(exc, FileNotFoundError):
        return "codex_rollout_missing"
    if isinstance(exc, TimeoutError):
        return "codex_rollout_budget"
    if isinstance(exc, PermissionError):
        return "codex_rollout_unsafe"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in {1, 13}:
        return "codex_rollout_unsafe"
    message = str(exc)
    if any(marker in message for marker in _UNSAFE_MARKERS):
        return "codex_rollout_unsafe"
    if any(marker in message for marker in _CORRUPT_MARKERS):
        return "codex_rollout_corrupt"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "codex_rollout_corrupt"
    return "codex_rollout_unverified"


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
    remaining = prefix.size
    with os.fdopen(fd, "rb", closefd=False) as stream:
        stream.seek(0)
        for _ in range(_MAX_RECORDS):
            _check(deadline)
            if remaining <= 0:
                break
            line = stream.readline(min(4 * 1024 * 1024 + 1, remaining))
            if not line:
                break
            if len(line) > 4 * 1024 * 1024:
                raise TimeoutError
            digest.update(line)
            remaining -= len(line)
            if line.endswith(b"\n"):
                yield line
        else:
            if remaining > 0 and stream.read(1):
                raise TimeoutError
    if remaining != 0 or digest.hexdigest() != prefix.sha256:
        raise ValueError("unstable source")
    if os.fstat(fd).st_size < prefix.size:
        raise ValueError("truncated prefix")


def _verify_source(stack: ExitStack, sid: str, deadline: float, prefix: RolloutPrefix) -> None:
    verified = _rollout_fd(stack, sid, deadline)
    if _prefix(verified, deadline, os.fstat(verified).st_size, allow_tail=True) != prefix:
        raise ValueError("rollout changed")
    _check(deadline)


def _verify_frozen_prefix(
    stack: ExitStack, sid: str, deadline: float, prefix: RolloutPrefix
) -> None:
    verified = _rollout_fd(stack, sid, deadline)
    if os.fstat(verified).st_size < prefix.size:
        raise ValueError("truncated prefix")
    if _prefix(verified, deadline, prefix.size, allow_tail=True) != prefix:
        raise ValueError("rollout changed")
    _check(deadline)


def _historical_cut(fd: int, deadline: float, size: int, not_after: datetime) -> int:
    """Return the byte offset of the last complete record at or before the cut."""
    if size > _MAX_BYTES:
        raise TimeoutError
    offset = 0
    records = 0
    with os.fdopen(fd, "rb", closefd=False) as stream:
        stream.seek(0)
        while offset < size:
            _check(deadline)
            line = stream.readline(min(4 * 1024 * 1024 + 1, size - offset))
            if not line:
                break
            if len(line) > 4 * 1024 * 1024:
                raise TimeoutError
            if not line.endswith(b"\n"):
                break
            records += 1
            if records > _MAX_RECORDS:
                raise TimeoutError
            try:
                record = json.loads(line, object_pairs_hook=_unique)
                stamp = record.get("timestamp")
                at = _instant(stamp) if stamp is not None else None
            except (ValueError, KeyError, TypeError, RecursionError, json.JSONDecodeError):
                offset += len(line)
                continue
            if at is not None and at > not_after:
                break
            offset += len(line)
    if offset <= 0:
        raise ValueError("incomplete prefix")
    return offset


def anchor(invocation: dict[str, object], store: SqliteSchedulerStore | None = None) -> None:
    """Freeze the pre-dispatch prefix inside the scheduler's launch intent."""
    sid = invocation.get("reviewer_session_id") or invocation.get("session_id")
    if isinstance(sid, str) and sid:
        # Record the launch instant before any reader failure. A timestamp
        # alone does not authenticate the interval; it only preserves the
        # window when a safe prefix cannot be obtained.
        invocation["usage_window_start"] = datetime.now(UTC).isoformat()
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
                elif incomplete or scan.malformed:
                    invocation["usage_prefix_error"] = "codex_rollout_corrupt"
        except Exception as exc:
            invocation["usage_prefix_error"] = classify_rollout_failure(exc)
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


def _category_counts(usage: ProviderNativeUsage) -> dict[str, int]:
    """Known categories and their complements must each fit the measured span."""
    inputs, outputs = usage.input_tokens, usage.output_tokens
    assert inputs is not None and outputs is not None
    read, write = usage.cached_input_tokens, usage.cache_write_input_tokens
    reasoning = usage.reasoning_output_tokens
    counts = {}
    if read is not None:
        counts["read"] = read
        counts["other_than_read"] = inputs - read
    if write is not None:
        counts["write"] = write
        counts["other_than_write"] = inputs - write
    if read is not None and write is not None:
        counts["neither_read_nor_write"] = inputs - read - write
    if reasoning is not None:
        counts["reasoning"] = reasoning
        counts["other_output"] = outputs - reasoning
    return counts


@dataclass
class _LocalCounter:
    """Last-increment evidence belongs to one distinct task checkpoint."""

    previous: ProviderNativeUsage | None
    last: ProviderNativeUsage | None
    conflict: bool = False
    _minimum: dict[str, int] = field(default_factory=dict, init=False)

    # Only complementary sparse snapshots can add a new joint cache bound.
    # Index minima by input/output and compatible reasoning, never by notice.
    _sparse: dict[tuple[int, int, int | None | str, str], int] = field(
        default_factory=dict, init=False
    )

    def __post_init__(self) -> None:
        if self.last is not None:
            self._retain_constraints(self.last)

    def _retain_constraints(self, last: ProviderNativeUsage) -> None:
        counts = _category_counts(last)
        if ("read" in counts) != ("write" in counts):
            inputs, outputs = last.input_tokens, last.output_tokens
            assert inputs is not None and outputs is not None
            reason = last.reasoning_output_tokens
            own, other = ("read", "write") if "read" in counts else ("write", "read")
            # An omitted reasoning count matches every count. Otherwise only
            # equal or omitted counts can describe the same increment.
            for match in ("any",) if reason is None else (None, reason):
                complement = self._sparse.get((inputs, outputs, match, other))
                if complement is not None:
                    remaining = inputs - counts[own] - complement
                    if remaining >= 0:
                        counts["neither_read_nor_write"] = max(
                            remaining, counts.get("neither_read_nor_write", 0)
                        )
            for group in (reason, "any"):
                key = (inputs, outputs, group, own)
                self._sparse[key] = min(counts[own], self._sparse.get(key, inputs))
        for name, value in counts.items():
            self._minimum[name] = max(self._minimum.get(name, 0), value)

    def repeat(self, end: ProviderNativeUsage, last: ProviderNativeUsage | None) -> None:
        span = _checked_difference(end, self.previous) if self.previous is not None else end
        # At an unchanged task origin a positive last usage is the preceding
        # task's quota notice, even if a measured zero arrived first.
        if (
            self.previous is not None
            and not (span.input_tokens or span.output_tokens)
            and last is not None
            and (last.input_tokens or last.output_tokens)
        ):
            return
        if last is not None:
            _checked_difference(span, last)
            self._retain_constraints(last)
        # Revalidate all constraints after either the endpoint or an increment
        # gains categories. A conflict forbids attribution, not validation.
        for name, available in _category_counts(span).items():
            if available < self._minimum.get(name, 0):
                raise _AttributionGap
        if self.conflict:
            return
        if self.last is None:
            self.last = last
            return
        if last is not None:
            try:
                self.last = merge_snapshot(self.last, last)
            except ValueError:
                self.conflict = True
                self.last = None
                return
        _checked_difference(span, self.last)

    def local_base(self, end: ProviderNativeUsage) -> ProviderNativeUsage | None:
        if self.last is None or not (self.last.input_tokens or self.last.output_tokens):
            return None
        return _checked_difference(end, self.last)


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
    counter: _LocalCounter | None = None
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
            counter = None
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
            if old and counter is None:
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
                advanced = bool(delta.input_tokens or delta.output_tokens)
                if not advanced:
                    value = _checked_snapshot(previous, value)
                    if counter is None and last and (last.input_tokens or last.output_tokens):
                        # A carried quota notice enriches the endpoint without
                        # measuring the new task or establishing a local base.
                        current = value
                        continue
                if counter is not None and not advanced:
                    current = value
                    counter.repeat(current, last)
                    if not old and count == 1:
                        first_local = current
                        # Only a global gap derives the start from last usage.
                        # A verified task baseline must survive every repeat.
                        if global_update:
                            before = counter.local_base(current)
                        if before is None:
                            minimum = current
                    continue
                if global_update and counter is None:
                    advanced_after_global = advanced
                    if not last or not (last.input_tokens or last.output_tokens):
                        before = None
                    else:
                        # Only the final increment corroborated by this task is certain.
                        before = _checked_difference(value, last)
                if last and advanced:
                    _checked_difference(delta, last)
            counter = _LocalCounter(previous, last)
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
    # A direct measurement can supply categories absent from the difference.
    # Keep the original session endpoints intact for subsequent attempts.
    increment = None
    if counter is not None and counter.last is not None:
        amount = _checked_difference(current, base)
        last = counter.last
        if last.input_tokens == amount.input_tokens and last.output_tokens == amount.output_tokens:
            enriched = _checked_snapshot(amount, last)
            if enriched != amount:
                _checked_difference(current, last)
                increment = last
    return RolloutInterval(
        local_increment=increment,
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
    if not sid:
        return {}
    if not invocation.get("usage_window_start"):
        error = invocation.get("usage_prefix_error")
        if isinstance(error, str) and error:
            return {"usage_rollout_error": error}
        return {"usage_rollout_error": "codex_rollout_unverified"}
    try:
        deadline = time.monotonic() + _SECONDS
        expected = invocation.get("reviewer_session_id") or invocation.get("session_id")
        prior = None
        if expected:
            if expected != sid:
                raise ValueError("wrong session")
            if invocation.get("usage_prefix") is None:
                error = invocation.get("usage_prefix_error")
                if isinstance(error, str) and error:
                    return {"usage_rollout_error": error}
                return {"usage_rollout_error": "codex_rollout_unverified"}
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
        if incomplete or window.malformed:
            # A rejected interval cannot authorize an increment. Its complete,
            # stable records can still refute the session stdout fallback.
            if isinstance(result, tuple) and has_stdout and result[0] is not None:
                damaged: dict[str, object] = {
                    "usage_rollout_base": result[0].model_dump(mode="json"),
                    "usage_rollout_error": "codex_rollout_corrupt",
                }
                return damaged
            if isinstance(result, RolloutInterval) and stdout_endpoint is not None:
                if not result.complete:
                    return {"usage_rollout_error": "codex_rollout_attribution_gap"}
                try:
                    merge_snapshot(result.end, stdout_endpoint)
                except ValueError:
                    return {"usage_rollout_error": "codex_rollout_conflict"}
            if ambiguous_turn:
                return {"usage_rollout_error": "codex_rollout_unverified"}
            return {"usage_rollout_error": "codex_rollout_corrupt"}
        if ambiguous_turn:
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
    except Exception as exc:
        code = classify_rollout_failure(exc)
        return {"usage_rollout_error": code}


@dataclass(frozen=True)
class RecoveredTask:
    """Numeric task frontier recovered from one authenticated rollout prefix."""

    turn_key: str
    model: str | None
    start: str
    stop: str | None
    closed: bool
    count: int
    base: ProviderNativeUsage | None
    end: ProviderNativeUsage | None
    first_local: ProviderNativeUsage | None
    prefix: RolloutPrefix
    prior: RolloutPrefix | None
    measured_at: str | None = None
    last_local: ProviderNativeUsage | None = None
    first_last: ProviderNativeUsage | None = None
    first_last_conflict: bool = False
    local_base: ProviderNativeUsage | None = None
    global_gap: bool = False
    trailing_gap: bool = False
    checkpoints: tuple[ProviderNativeUsage, ...] = ()


@dataclass(frozen=True)
class FrozenSessionRollout:
    """One confined read of an authenticated session, frozen at a cut."""

    session_key: str
    prefix: RolloutPrefix | None
    tasks: tuple[RecoveredTask, ...]
    diagnostic: str | None = None
    ambiguous_turns: tuple[str, ...] = ()


def freeze_authenticated_rollout(
    sid: str, *, not_after: datetime | None = None
) -> FrozenSessionRollout:
    """Read one ledger-bound session without following links or storing text."""
    deadline = time.monotonic() + _SECONDS
    try:
        with ExitStack() as stack:
            fd = _rollout_fd(stack, sid, deadline)
            size = os.fstat(fd).st_size
            if not_after is not None:
                size = _historical_cut(fd, deadline, size, not_after)
            prefix = _prefix(fd, deadline, size, allow_tail=True)
            incomplete = os.pread(fd, 1, prefix.size - 1) != b"\n" if prefix.size else True
            tasks, diagnostic, ambiguous_turns = _parse_recovered_tasks(
                _lines(fd, prefix, deadline), sid=sid, prefix=prefix
            )
            _verify_frozen_prefix(stack, sid, deadline, prefix)
            if incomplete and diagnostic is None:
                diagnostic = "codex_rollout_corrupt"
            return FrozenSessionRollout(
                session_key=session_key(sid),
                prefix=prefix,
                tasks=tuple(tasks),
                diagnostic=diagnostic,
                ambiguous_turns=ambiguous_turns,
            )
    except Exception as exc:
        return FrozenSessionRollout(
            session_key=session_key(sid),
            prefix=None,
            tasks=(),
            diagnostic=classify_rollout_failure(exc),
        )


def revalidate_authenticated_rollout(sid: str, prefix: RolloutPrefix) -> str | None:
    """Return a conflict code when the frozen prefix is no longer intact."""
    return revalidate_authenticated_prefixes(sid, (prefix,))


def revalidate_authenticated_prefixes(sid: str, prefixes: Sequence[RolloutPrefix]) -> str | None:
    """Validate required prefixes with one confined open and incremental hashes."""
    failed, conflict = inspect_authenticated_prefixes(sid, prefixes)
    if conflict:
        return conflict
    return "codex_rollout_corrupt" if failed else None


def inspect_authenticated_prefixes(
    sid: str, prefixes: Sequence[RolloutPrefix]
) -> tuple[tuple[RolloutPrefix, ...], str | None]:
    """Return the prefixes that no longer match, using one confined session read."""
    unique = tuple(dict.fromkeys(prefixes))
    if not unique:
        return (), None
    deadline = time.monotonic() + _SECONDS
    try:
        with ExitStack() as stack:
            fd = _rollout_fd(stack, sid, deadline)
            size = os.fstat(fd).st_size
            needed = sorted({prefix.size for prefix in unique})
            if needed[-1] > _MAX_BYTES:
                raise TimeoutError
            digest = hashlib.sha256()
            offset = 0
            hashes: dict[int, str] = {}
            failed: list[RolloutPrefix] = []
            for target in needed:
                if size < target:
                    failed.extend(prefix for prefix in unique if prefix.size >= target)
                    break
                while offset < target:
                    _check(deadline)
                    chunk = os.pread(fd, min(128 * 1024, target - offset), offset)
                    if not chunk:
                        failed.extend(prefix for prefix in unique if prefix.size >= target)
                        break
                    digest.update(chunk)
                    offset += len(chunk)
                else:
                    hashes[target] = digest.copy().hexdigest()
                    continue
                break
            for prefix in unique:
                if prefix in failed:
                    continue
                if hashes.get(prefix.size) != prefix.sha256:
                    failed.append(prefix)
            _check(deadline)
        return tuple(failed), None
    except Exception as exc:
        return (), classify_rollout_failure(exc)


def _parse_recovered_tasks(
    lines: Iterator[bytes], *, sid: str, prefix: RolloutPrefix
) -> tuple[list[RecoveredTask], str | None, tuple[str, ...]]:
    del prefix
    tasks: list[RecoveredTask] = []
    checkpoints: list[ProviderNativeUsage] = []
    active: dict[str, object] | None = None
    counter: _LocalCounter | None = None
    seen: set[str] = set()
    duplicates: set[str] = set()
    current: ProviderNativeUsage | None = None
    timestamp = None
    diagnostic = None
    consumed = bytearray()
    prior_prefix: RolloutPrefix | None = None
    global_gap = False
    ambiguous_gap = False
    last_closed: RecoveredTask | None = None
    quarantined: str | None = None
    for ordinal, line in enumerate(lines, 1):
        consumed.extend(line)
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
            if event == "token_count" and payload.get("info") is not None:
                counters = payload["info"]
                if not isinstance(counters, dict) or "total_token_usage" not in counters:
                    raise ValueError("missing total usage")
        except (ValueError, KeyError, TypeError, RecursionError, json.JSONDecodeError):
            diagnostic = "codex_rollout_corrupt"
            break
        if event == "task_started":
            if quarantined is not None and task != quarantined:
                quarantined = None
            if quarantined is not None:
                diagnostic = "codex_rollout_ambiguous"
                continue
            if active is not None:
                if not isinstance(task, str) or not task:
                    diagnostic = "codex_rollout_ambiguous"
                    break
                if task in seen:
                    diagnostic = "codex_rollout_ambiguous"
                    duplicates.add(session_key(str(active["turn"])))
                    duplicates.add(session_key(task))
                    quarantined = task
                    active = None
                    current = None
                    global_gap = True
                    ambiguous_gap = True
                    last_closed = None
                    continue
                prefix_end = len(consumed) - len(line)
                finished = _recovered_task_from_active(
                    active,
                    checkpoints=tuple(checkpoints),
                    prefix=_consumed_prefix(consumed[:prefix_end]),
                    prior=prior_prefix,
                    stop=None,
                    closed=False,
                )
                tasks.append(finished)
                prior_prefix = finished.prefix
                active = None
            if not isinstance(task, str) or not task:
                diagnostic = "codex_rollout_ambiguous"
                break
            if task in seen:
                diagnostic = "codex_rollout_ambiguous"
                duplicates.add(session_key(task))
                quarantined = task
                current = None
                global_gap = True
                ambiguous_gap = True
                last_closed = None
                continue
            seen.add(task)
            last_closed = None
            counter = None
            checkpoints = []
            active = {
                "turn": task,
                "model": None,
                "start": at.isoformat(),
                "count": 0,
                "base": current,
                "end": current,
                "first_local": None,
                "last_local": None,
                "first_last": None,
                "local_base": None,
                "measured_at": None,
                "global_gap": global_gap,
                "ambiguous_gap": ambiguous_gap,
            }
            global_gap = False
            ambiguous_gap = False
            continue
        if quarantined is not None:
            diagnostic = "codex_rollout_ambiguous"
            if event in ("task_complete", "turn_aborted") and task == quarantined:
                quarantined = None
            continue
        if event == "turn_context":
            if active is None or (task is not None and task != active["turn"]):
                diagnostic = "codex_rollout_ambiguous"
                break
            model = payload.get("model")
            if isinstance(model, str) and model:
                if active["model"] not in (None, model):
                    diagnostic = "codex_rollout_ambiguous"
                    break
                active["model"] = model
            continue
        if active is None:
            if event == "token_count" and payload.get("info") is not None:
                try:
                    info = payload["info"]
                    value = _usage(info["total_token_usage"])
                    last = (
                        _usage(info["last_token_usage"])
                        if info.get("last_token_usage") is not None
                        else None
                    )
                    if current is not None:
                        same_totals = (
                            current.input_tokens == value.input_tokens
                            and current.output_tokens == value.output_tokens
                        )
                        if same_totals:
                            value = merge_snapshot(current, value)
                        delta = _checked_difference(value, current)
                        if last and (delta.input_tokens or delta.output_tokens):
                            _checked_difference(delta, last)
                        if (
                            not (delta.input_tokens or delta.output_tokens)
                            and last
                            and (last.input_tokens or last.output_tokens)
                        ):
                            current = value
                            continue
                        if delta.input_tokens or delta.output_tokens:
                            global_gap = True
                            if last_closed is not None:
                                last_closed = replace(last_closed, trailing_gap=True)
                                if tasks and tasks[-1].turn_key == last_closed.turn_key:
                                    tasks[-1] = last_closed
                    elif current is None:
                        positive = bool(
                            (value.input_tokens or value.output_tokens)
                            or (last and (last.input_tokens or last.output_tokens))
                        )
                        if last and (last.input_tokens or last.output_tokens):
                            _checked_difference(value, last)
                        if last_closed is not None and positive:
                            global_gap = True
                            last_closed = replace(last_closed, trailing_gap=True)
                            if tasks and tasks[-1].turn_key == last_closed.turn_key:
                                tasks[-1] = last_closed
                        elif last_closed is None and positive:
                            global_gap = True
                        elif last_closed is None:
                            global_gap = False
                    current = value
                except (ValueError, _AttributionGap):
                    diagnostic = "codex_rollout_attribution_gap"
                    break
            continue
        if task is not None and task != active["turn"]:
            diagnostic = "codex_rollout_ambiguous"
            break
        if event == "token_count" and payload.get("info") is not None:
            try:
                info = payload["info"]
                value = _usage(info["total_token_usage"])
                last = (
                    _usage(info["last_token_usage"])
                    if info.get("last_token_usage") is not None
                    else None
                )
                previous = active["end"] if isinstance(active["end"], ProviderNativeUsage) else None
                if previous is None and isinstance(active["base"], ProviderNativeUsage):
                    previous = active["base"]
                if previous is None and current is not None:
                    previous = current
                if previous is not None:
                    same_totals = (
                        previous.input_tokens == value.input_tokens
                        and previous.output_tokens == value.output_tokens
                    )
                    if same_totals:
                        value = merge_snapshot(previous, value)
                    if same_totals and counter is not None:
                        counter.repeat(value, last)
                        checkpoints[-1] = value
                        active["end"] = current = value
                        active["last_local"] = counter.last
                        if active["count"] == 1:
                            active["first_local"] = value
                            active["first_last"] = counter.last
                            active["first_last_conflict"] = counter.conflict
                            active["local_base"] = counter.local_base(value)
                        continue
                    delta = _checked_difference(value, previous)
                    if last and (delta.input_tokens or delta.output_tokens):
                        _checked_difference(delta, last)
                    if same_totals and last and (last.input_tokens or last.output_tokens):
                        # A quota repeat from the preceding task is not local.
                        active["end"] = current = value
                        continue
                counter = _LocalCounter(previous, last)
                checkpoints.append(value)
                count = active["count"]
                active["count"] = (count if isinstance(count, int) else 0) + 1
                if active["count"] == 1:
                    active["first_local"] = value
                    active["first_last"] = last
                    active["local_base"] = counter.local_base(value)
                elif active.get("ambiguous_gap") or active["local_base"] is None:
                    # A later last usage must not shrink an in-task span.
                    active["local_base"] = active["first_local"]
            except ValueError:
                diagnostic = "codex_rollout_attribution_gap"
                break
            active["last_local"] = last
            active["end"] = value
            active["measured_at"] = at.isoformat()
            current = value
            continue
        if event in ("task_complete", "turn_aborted"):
            if task != active["turn"]:
                diagnostic = "codex_rollout_ambiguous"
                break
            finished = _recovered_task_from_active(
                active,
                checkpoints=tuple(checkpoints),
                prefix=_consumed_prefix(consumed),
                prior=prior_prefix,
                stop=at.isoformat(),
                closed=event == "task_complete",
            )
            tasks.append(finished)
            prior_prefix = finished.prefix
            last_closed = finished
            active = None
    if active is not None and diagnostic is None:
        tasks.append(
            _recovered_task_from_active(
                active,
                checkpoints=tuple(checkpoints),
                prefix=_consumed_prefix(consumed),
                prior=prior_prefix,
                stop=None,
                closed=False,
            )
        )
    if duplicates:
        tasks = [task for task in tasks if task.turn_key not in duplicates]
    return tasks, diagnostic, tuple(sorted(duplicates))


def _recovered_task_from_active(
    active: dict[str, object],
    *,
    checkpoints: tuple[ProviderNativeUsage, ...],
    prefix: RolloutPrefix,
    prior: RolloutPrefix | None,
    stop: str | None,
    closed: bool,
) -> RecoveredTask:
    return RecoveredTask(
        turn_key=session_key(str(active["turn"])),
        checkpoints=checkpoints,
        model=active["model"] if isinstance(active["model"], str) else None,
        start=str(active["start"]),
        stop=stop,
        closed=closed,
        count=active["count"] if isinstance(active["count"], int) else 0,
        base=active["base"] if isinstance(active["base"], ProviderNativeUsage) else None,
        end=active["end"] if isinstance(active["end"], ProviderNativeUsage) else None,
        first_local=active["first_local"]
        if isinstance(active["first_local"], ProviderNativeUsage)
        else None,
        prefix=prefix,
        prior=prior,
        measured_at=active["measured_at"] if isinstance(active["measured_at"], str) else None,
        last_local=active["last_local"]
        if isinstance(active["last_local"], ProviderNativeUsage)
        else None,
        first_last_conflict=bool(active.get("first_last_conflict")),
        first_last=active["first_last"]
        if isinstance(active["first_last"], ProviderNativeUsage)
        else None,
        local_base=active["local_base"]
        if isinstance(active["local_base"], ProviderNativeUsage)
        else None,
        global_gap=bool(active.get("global_gap")),
        trailing_gap=False,
    )


def _consumed_prefix(consumed: bytearray | bytes) -> RolloutPrefix:
    if not consumed:
        raise ValueError("incomplete prefix")
    return RolloutPrefix(size=len(consumed), sha256=hashlib.sha256(consumed).hexdigest())
