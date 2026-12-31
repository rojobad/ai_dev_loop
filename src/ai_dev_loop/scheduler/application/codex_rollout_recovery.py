"""Recover demonstrable Codex increments from ledger-bound session rollouts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from ai_dev_loop.scheduler.application.codex_rollout import (
    FrozenSessionRollout,
    RecoveredTask,
    freeze_authenticated_rollout,
    inspect_authenticated_prefixes,
)
from ai_dev_loop.scheduler.domain.codex_attribution import (
    AttributionGap,
    ChainState,
    compatible_advance,
    enrich_origin,
    internal_crossing_floor,
    revalidate_enriched_point,
    revalidate_spans,
    stronger_floor,
)
from ai_dev_loop.scheduler.domain.codex_usage import (
    RolloutInterval,
    RolloutPrefix,
    difference,
    merge_snapshot,
    reconcile_complete_turn_amount,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage


@dataclass
class RecoveryAttempt:
    """Internal recovery candidate. Session ids never leave this object."""

    attempt_id: str
    session_id: str | None
    session: str | None
    role: str | None
    model: str | None
    bootstrap: bool
    previous_attempt_id: str | None
    causal_order: int
    endpoint: ProviderNativeUsage | None
    closed: bool
    stdout_turn: str | None
    launch_at: str | None
    completed_at: str | None
    already_proven: bool
    evidence_ok: bool = False
    identity_ok: bool = True
    recovered: bool = False
    diagnostic: str | None = None
    rollout: RolloutInterval | None = None
    prefix: RolloutPrefix | None = None
    recovered_end: ProviderNativeUsage | None = None
    stdout_ambiguous: bool = False
    launch_prefix: RolloutPrefix | None = None
    scope: str | None = None
    failed: bool = False
    rollback_floor: ProviderNativeUsage | None = None
    local_increment: ProviderNativeUsage | None = None


@dataclass
class SessionCut:
    session_id: str
    frozen: FrozenSessionRollout


@dataclass
class RecoveryCache:
    """One confined walk per authenticated session for a single preview."""

    cuts: dict[str, SessionCut] = field(default_factory=dict)
    opens: int = 0
    opened_ids: list[str] = field(default_factory=list)

    def freeze(self, session_id: str, *, not_after: datetime | None) -> FrozenSessionRollout:
        existing = self.cuts.get(session_id)
        if existing is not None:
            return existing.frozen
        frozen = freeze_authenticated_rollout(session_id, not_after=not_after)
        self.cuts[session_id] = SessionCut(session_id=session_id, frozen=frozen)
        self.opens += 1
        self.opened_ids.append(session_id)
        return frozen

    def revalidate(self) -> str | None:
        for cut in self.cuts.values():
            prefix = cut.frozen.prefix
            if prefix is None:
                continue
            failed, conflict = inspect_authenticated_prefixes(cut.session_id, (prefix,))
            if not conflict and failed:
                conflict = "codex_rollout_corrupt"
            if conflict:
                return conflict
        return None

    def opaque_cuts(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for cut in sorted(self.cuts.values(), key=lambda item: item.frozen.session_key):
            prefix = cut.frozen.prefix
            rows.append(
                {
                    "session_key": cut.frozen.session_key,
                    "size": None if prefix is None else prefix.size,
                    "sha256": None if prefix is None else prefix.sha256,
                    "diagnostic": cut.frozen.diagnostic,
                }
            )
        return rows


def recover_codex_attempts(
    attempts: list[RecoveryAttempt], cache: RecoveryCache | None = None
) -> RecoveryCache:
    """Match authenticated attempts to unique rollout tasks. Never use position alone."""
    cache = cache or RecoveryCache()
    grouped: dict[str, list[RecoveryAttempt]] = {}
    for item in attempts:
        if not item.session:
            item.diagnostic = item.diagnostic or "codex_session_unverified"
            continue
        grouped.setdefault(item.session, []).append(item)
    for session, chain in grouped.items():
        chain.sort(key=lambda item: item.causal_order)
        raw = _authenticated_raw_session(chain, session)
        if raw is None:
            for item in chain:
                if not item.already_proven:
                    item.diagnostic = item.diagnostic or "codex_session_unverified"
            continue
        not_after = _chain_cut(chain)
        if not_after is None:
            for item in chain:
                if not item.already_proven:
                    item.diagnostic = item.diagnostic or "codex_rollout_unverified"
            continue
        frozen = cache.freeze(raw, not_after=not_after)
        if frozen.session_key != session:
            for item in chain:
                item.diagnostic = "codex_session_mismatch"
            continue
        if frozen.diagnostic and not frozen.tasks and not frozen.ambiguous_turns:
            for item in chain:
                if not item.already_proven:
                    item.diagnostic = frozen.diagnostic
                item.prefix = frozen.prefix
            continue
        _recover_chain(chain, frozen, raw)
    return cache


def _authenticated_raw_session(chain: list[RecoveryAttempt], session: str) -> str | None:
    raws = {item.session_id for item in chain if item.session_id}
    roles = {item.role for item in chain if item.role}
    if len(raws) != 1 or len(roles) != 1:
        return None
    if any(
        not item.evidence_ok or not item.identity_ok or item.session != session for item in chain
    ):
        return None
    raw = next(iter(raws))
    try:
        if str(UUID(raw)) != raw or session_key(raw) != session:
            return None
    except ValueError:
        return None
    return raw


def _chain_cut(chain: list[RecoveryAttempt]) -> datetime | None:
    stamps: list[datetime] = []
    for item in chain:
        if not item.completed_at:
            continue
        try:
            stamps.append(datetime.fromisoformat(item.completed_at))
        except ValueError:
            return None
    return max(stamps) if stamps else None


def _session_prefix_conflicts(raw: str, chain: list[RecoveryAttempt]) -> dict[str, str]:
    owned = [(item, item.launch_prefix) for item in chain if item.launch_prefix is not None]
    if not owned:
        return {}
    failed, conflict = inspect_authenticated_prefixes(raw, [prefix for _item, prefix in owned])
    if conflict:
        return {item.attempt_id: conflict for item, _prefix in owned}
    failed_keys = {(prefix.size, prefix.sha256) for prefix in failed}
    return {
        item.attempt_id: "codex_rollout_corrupt"
        for item, prefix in owned
        if (prefix.size, prefix.sha256) in failed_keys
    }


def _recover_chain(chain: list[RecoveryAttempt], frozen: FrozenSessionRollout, raw: str) -> None:
    tasks = list(frozen.tasks)
    claimed: dict[str, str] = {}
    matched: dict[str, RecoveredTask] = {}
    roles = {item.role for item in chain if item.role}
    if len(roles) != 1:
        for item in chain:
            item.diagnostic = "codex_session_mismatch"
        return
    prefix_conflicts = _session_prefix_conflicts(raw, chain)
    floor_state = ChainState()
    close_state = ChainState()
    rejected = {
        "codex_counter_discontinuity",
        "codex_invalid_counters",
        "codex_scope_unverified",
        "codex_scope_changed",
        "codex_rollout_conflict",
    }
    for item in chain:
        item.prefix = frozen.prefix
        if item.diagnostic in rejected:
            _note_chain_state(item, floor_state, close_state)
            continue
        prefix_conflict = prefix_conflicts.get(item.attempt_id)
        if prefix_conflict:
            item.diagnostic = prefix_conflict
            if item.already_proven:
                _reconcile_foreign_only(item, chain, tasks, matched)
            _note_chain_state(item, floor_state, close_state)
            continue
        if item.stdout_turn and session_key(item.stdout_turn) in frozen.ambiguous_turns:
            item.diagnostic = "codex_rollout_ambiguous"
            _note_chain_state(item, floor_state, close_state)
            continue
        task = _match_task(item, chain, tasks, claimed, matched)
        if task is None:
            if item.already_proven:
                _reconcile_proven(item, chain, tasks, matched, frozen)
            elif not item.diagnostic:
                item.diagnostic = frozen.diagnostic or "codex_rollout_unverified"
            _note_chain_state(item, floor_state, close_state)
            continue
        if task.turn_key in frozen.ambiguous_turns:
            item.diagnostic = "codex_rollout_ambiguous"
            _note_chain_state(item, floor_state, close_state)
            continue
        claimed[task.turn_key] = item.attempt_id
        matched[item.attempt_id] = task
        _apply_match(
            item,
            task,
            chain,
            tasks,
            matched,
            frozen,
            floor_state=floor_state,
            close_state=close_state,
        )
        _note_chain_state(item, floor_state, close_state)


def _match_task(
    item: RecoveryAttempt,
    chain: list[RecoveryAttempt],
    tasks: list[RecoveredTask],
    claimed: dict[str, str],
    matched: dict[str, RecoveredTask],
) -> RecoveredTask | None:
    if item.stdout_ambiguous:
        item.diagnostic = "codex_rollout_ambiguous"
        return None
    if not item.model:
        item.diagnostic = item.diagnostic or "codex_rollout_unverified"
        return None
    if not item.launch_at or not item.completed_at:
        item.diagnostic = item.diagnostic or "codex_rollout_unverified"
        return None
    if item.previous_attempt_id:
        previous = next(
            (other for other in chain if other.attempt_id == item.previous_attempt_id), None
        )
        if previous is None or previous.causal_order >= item.causal_order:
            item.diagnostic = "codex_rollout_unverified"
            return None
    if item.stdout_turn:
        key = session_key(item.stdout_turn)
        found = [task for task in tasks if task.turn_key == key]
        if len(found) != 1:
            item.diagnostic = "codex_rollout_ambiguous" if found else "codex_rollout_unverified"
            return None
        task = found[0]
        if task.turn_key in claimed:
            item.diagnostic = "codex_rollout_ambiguous"
            return None
        if not _task_associates(item, task, allow_open=not item.closed):
            item.diagnostic = item.diagnostic or "codex_rollout_unverified"
            return None
        return task
    previous_task = _previous_matched(item, chain, matched)
    next_task = _next_stdout_task(item, chain, tasks)
    candidates = []
    for task in tasks:
        if task.turn_key in claimed:
            continue
        if previous_task is not None and not _task_after(previous_task, task):
            continue
        if next_task is not None and not _task_after(task, next_task):
            continue
        if _task_associates(item, task, allow_open=True):
            candidates.append(task)
    if len(candidates) != 1:
        item.diagnostic = (
            "codex_rollout_ambiguous" if len(candidates) > 1 else "codex_rollout_unverified"
        )
        return None
    return candidates[0]


def _task_associates(
    item: RecoveryAttempt, task: RecoveredTask, *, allow_open: bool = False
) -> bool:
    if not task.model or task.model != item.model:
        return False
    if task.stop is None and not allow_open:
        return False
    if task.stop is None and item.closed:
        return False
    try:
        launch = datetime.fromisoformat(item.launch_at or "")
        completed = datetime.fromisoformat(item.completed_at or "")
        start = datetime.fromisoformat(task.start)
        stop = datetime.fromisoformat(task.stop) if task.stop else None
        measured = datetime.fromisoformat(task.measured_at) if task.measured_at else None
    except ValueError:
        return False
    if start < launch or start > completed:
        return False
    if stop is not None and (stop > completed or stop < launch):
        return False
    if task.count > 0:
        if measured is None or measured < launch or measured > completed:
            return False
        if stop is None and measured > completed:
            return False
    elif stop is None and not allow_open:
        return False
    return True


def _previous_matched(
    item: RecoveryAttempt,
    chain: list[RecoveryAttempt],
    matched: dict[str, RecoveredTask],
) -> RecoveredTask | None:
    previous = None
    for other in chain:
        if other.causal_order >= item.causal_order:
            break
        if other.attempt_id in matched:
            previous = matched[other.attempt_id]
    return previous


def _next_stdout_task(
    item: RecoveryAttempt, chain: list[RecoveryAttempt], tasks: list[RecoveredTask]
) -> RecoveredTask | None:
    for other in chain:
        if other.causal_order <= item.causal_order or not other.stdout_turn:
            continue
        key = session_key(other.stdout_turn)
        found = [task for task in tasks if task.turn_key == key]
        if len(found) == 1:
            return found[0]
    return None


def _task_after(earlier: RecoveredTask, later: RecoveredTask) -> bool:
    if earlier.prefix.size >= later.prefix.size:
        return False
    return not (earlier.stop and later.start and earlier.stop > later.start)


def _foreign_after(previous: RecoveredTask, tasks: list[RecoveredTask]) -> bool:
    for task in tasks:
        if task.turn_key == previous.turn_key:
            continue
        if _task_after(previous, task):
            return True
    return False


def _reconcile_foreign_only(
    item: RecoveryAttempt,
    chain: list[RecoveryAttempt],
    tasks: list[RecoveredTask],
    matched: dict[str, RecoveredTask],
) -> None:
    previous = _previous_matched(item, chain, matched)
    if previous is not None and _foreign_after(previous, tasks):
        item.diagnostic = item.diagnostic or "codex_rollout_attribution_gap"


def _reconcile_proven(
    item: RecoveryAttempt,
    chain: list[RecoveryAttempt],
    tasks: list[RecoveredTask],
    matched: dict[str, RecoveredTask],
    frozen: FrozenSessionRollout,
) -> None:
    del frozen
    if item.stdout_ambiguous:
        item.diagnostic = item.diagnostic or "codex_rollout_ambiguous"
        return
    current = None
    if item.stdout_turn:
        key = session_key(item.stdout_turn)
        found = [task for task in tasks if task.turn_key == key]
        if len(found) == 1 and _task_associates(item, found[0], allow_open=not item.closed):
            current = found[0]
            matched[item.attempt_id] = current
        elif len(found) == 1:
            item.diagnostic = item.diagnostic or "codex_rollout_unverified"
            return
        if current is not None and current.end is not None and item.endpoint is not None:
            if item.scope == "turn":
                if current.count <= 0:
                    if current.global_gap or current.trailing_gap:
                        item.diagnostic = item.diagnostic or "codex_rollout_global_gap"
                    return
                gap = _surrounding_gap(item, current, chain, tasks, matched)
                partial = gap or current.global_gap
                try:
                    demonstrated = _turn_rollout_amount(
                        item, current, base=current.base, gap=partial
                    )
                    if demonstrated is None:
                        return
                    item.endpoint = (
                        reconcile_complete_turn_amount(item.endpoint, demonstrated)
                        if partial
                        else merge_snapshot(item.endpoint, demonstrated)
                    )
                except ValueError:
                    item.diagnostic = "codex_rollout_conflict"
                    item.endpoint = None
                    return
            else:
                try:
                    item.endpoint = merge_snapshot(item.endpoint, current.end)
                except ValueError:
                    item.diagnostic = "codex_rollout_conflict"
                    return
                if current.count <= 0:
                    if _surrounding_gap(item, current, chain, tasks, matched):
                        item.diagnostic = item.diagnostic or "codex_rollout_attribution_gap"
                    return
    previous = _previous_matched(item, chain, matched)
    current = current or matched.get(item.attempt_id)
    if current is not None and _surrounding_gap(item, current, chain, tasks, matched):
        item.diagnostic = item.diagnostic or "codex_rollout_attribution_gap"
        return
    if previous is not None and current is not None and _foreign_between(previous, current, tasks):
        if not _has_local_proof(current):
            item.diagnostic = item.diagnostic or "codex_rollout_attribution_gap"
        return
    if previous is not None and current is None and _foreign_after(previous, tasks):
        item.diagnostic = item.diagnostic or "codex_rollout_attribution_gap"


def _increments_fit(task: RecoveredTask, base: ProviderNativeUsage | None) -> bool:
    """Recheck the first and final increments against a reconstructed origin."""
    if task.first_last_conflict:
        return False
    if base is None:
        return True
    try:
        for end, last in ((task.first_local, task.first_last), (task.end, task.last_local)):
            if end is not None and last is not None and (last.input_tokens or last.output_tokens):
                difference(difference(end, base), last)
    except ValueError:
        return False
    return True


def _apply_match(
    item: RecoveryAttempt,
    task: RecoveredTask,
    chain: list[RecoveryAttempt],
    tasks: list[RecoveredTask],
    matched: dict[str, RecoveredTask],
    frozen: FrozenSessionRollout,
    *,
    floor_state: ChainState,
    close_state: ChainState,
) -> None:
    foreign = _surrounding_gap(item, task, chain, tasks, matched)
    local_proof = _has_local_proof(task)
    if task.end is None or task.count <= 0:
        if item.already_proven and item.endpoint is not None:
            if foreign or task.global_gap or task.trailing_gap:
                item.diagnostic = (
                    "codex_rollout_global_gap"
                    if task.global_gap or task.trailing_gap
                    else "codex_rollout_attribution_gap"
                )
            return
        if foreign:
            item.diagnostic = "codex_rollout_attribution_gap"
        elif not item.already_proven:
            item.diagnostic = frozen.diagnostic or "codex_rollout_unverified"
        return
    endpoint = task.end
    spans_checked = False
    if item.endpoint is not None and item.scope != "turn":
        try:
            endpoint = merge_snapshot(item.endpoint, task.end)
            last = None if task.first_last_conflict else (task.last_local or task.first_last)
            base = task.base
            if (
                base is not None
                and task.end is not None
                and base.input_tokens == task.end.input_tokens
                and base.output_tokens == task.end.output_tokens
            ):
                # A repeated endpoint is not a zero-length span for last usage.
                base = None
            previous_item = _previous_attempt(item, chain)
            origin = None
            if previous_item is not None:
                origin = previous_item.endpoint or previous_item.recovered_end
            previous_checkpoint = task.checkpoints[-2] if len(task.checkpoints) >= 2 else None
            revalidate_enriched_point(
                task.end,
                item.endpoint,
                base=enrich_origin(base, origin),
                last=last,
                minima=dict(task.minima) if task.minima else None,
                previous=previous_checkpoint,
                origin=origin,
                spans=task.spans,
                floor=stronger_floor(floor_state.floor, close_state.floor),
            )
            spans_checked = True
        except (AttributeError, ValueError, AttributionGap):
            item.diagnostic = "codex_rollout_conflict"
            return
    previous_item = _previous_attempt(item, chain)
    previous_task = matched.get(previous_item.attempt_id) if previous_item is not None else None
    unmatched_predecessor = previous_item is not None and previous_task is None
    stale_counterless = previous_task is not None and previous_task.count <= 0
    previous_open = previous_task is not None and not previous_task.closed
    authenticated_base = (
        previous_task.end
        if previous_task is not None and previous_task.end is not None
        else (_zero() if item.bootstrap else None)
    )
    base = (
        authenticated_base
        if unmatched_predecessor or (not item.bootstrap and previous_task is None)
        else (task.base if task.base is not None else (_zero() if item.bootstrap else None))
    )
    # A gap can prevent whole-task subtraction without erasing the
    # authenticated amount already credited before this task.
    demonstrated_floor = floor_state.floor
    predecessor_total = close_state.close if close_state.continuous else None
    broken_continuity = (
        not close_state.continuous and previous_item is not None and not item.bootstrap
    )
    if broken_continuity and predecessor_total is None:
        # A measured independent turn after a genuine gap is not a complete origin.
        base = None
    if task.spans and task.end is not None and not spans_checked:
        span_origin = predecessor_total
        if previous_item is not None:
            prior_point = previous_item.recovered_end
            if prior_point is None and previous_item.scope != "turn":
                prior_point = previous_item.endpoint
            span_origin = (
                enrich_origin(prior_point, predecessor_total) or predecessor_total or prior_point
            )
        try:
            revalidate_spans(
                task.spans,
                origin=span_origin,
                endpoint=task.end,
                floor=stronger_floor(floor_state.floor, close_state.floor),
            )
        except AttributionGap:
            item.diagnostic = "codex_rollout_attribution_gap"
            return
    reconciled = None if foreign or task.global_gap or task.trailing_gap else predecessor_total
    reconstructed_incompatible = predecessor_total is not None and not _compatible_session_baseline(
        predecessor_total, task.end
    )
    if (
        reconciled is not None
        and not reconstructed_incompatible
        and (base is None or stale_counterless or _baseline_is_older(base, reconciled))
    ):
        base = reconciled
    stale_without_baseline = stale_counterless and reconciled is None and not item.bootstrap
    untrusted_predecessor = (
        previous_open
        or stale_without_baseline
        or reconstructed_incompatible
        or unmatched_predecessor
        or broken_continuity
    )
    # A close below the reconstructed predecessor cannot start the next
    # subtraction. Keep that floor until a local checkpoint clears it.
    floor = previous_item.rollback_floor if previous_item is not None else None
    counted = stronger_floor(demonstrated_floor, predecessor_total)
    if reconstructed_incompatible or (
        counted is not None
        and task.first_local is not None
        and not _compatible_session_baseline(counted, task.first_local)
    ):
        floor = counted
    elif (
        base is not None
        and task.first_local is not None
        and not _compatible_session_baseline(base, task.first_local)
    ):
        floor = base
    first_local = task.first_local
    count = task.count
    crossing = internal_crossing_floor(task.checkpoints, stronger_floor(counted, floor))
    if crossing is not None:
        floor = stronger_floor(floor, crossing)
    if floor is not None:
        if item.already_proven and item.scope == "turn":
            return
        if not _compatible_session_baseline(floor, endpoint):
            item.rollback_floor = floor
            item.closed = False
            item.diagnostic = "codex_counter_discontinuity"
            return
        # Only differences entirely beyond the rollback are independent.
        # Never infer the missing part of the crossing increment.
        count = 0
        for checkpoint in reversed(task.checkpoints):
            if not _compatible_session_baseline(floor, checkpoint):
                break
            first_local = checkpoint
            count += 1
        if count < 2:
            if task.closed:
                _preserve_closed_endpoint(
                    item, task, frozen, diagnostic="codex_counter_discontinuity"
                )
            else:
                item.diagnostic = "codex_counter_discontinuity"
            return
        base = first_local
        untrusted_predecessor = True
    # Even an unattributed gap close can authorize a successor subtraction.
    # Admit it only after the same rollback check as a measured interval.
    if not local_proof and (task.global_gap or (foreign and not item.already_proven)):
        gap = "codex_rollout_global_gap" if task.global_gap else "codex_rollout_attribution_gap"
        if task.closed:
            _preserve_closed_endpoint(item, task, frozen, diagnostic=gap)
            return
        if not item.already_proven:
            item.diagnostic = gap
            return
    if untrusted_predecessor and not local_proof:
        if item.already_proven and item.scope == "turn":
            return
        if task.closed and task.end is not None:
            _preserve_closed_endpoint(
                item,
                task,
                frozen,
                diagnostic="codex_rollout_attribution_gap",
            )
            return
        if not item.already_proven:
            item.diagnostic = "codex_rollout_attribution_gap"
            return
    suffix_only = floor is not None
    if not suffix_only and (
        not _increments_fit(task, base)
        or (
            predecessor_total is not None
            and reconciled is None
            and not _increments_fit(task, predecessor_total)
        )
    ):
        if task.count > 1 and task.first_local is not None and local_proof:
            base = task.first_local
            untrusted_predecessor = True
            suffix_only = True
        elif item.already_proven and item.scope == "turn":
            return
        elif task.closed and task.end is not None:
            _preserve_closed_endpoint(
                item,
                task,
                frozen,
                diagnostic="codex_counter_discontinuity",
            )
            return
        else:
            item.diagnostic = "codex_counter_discontinuity"
            item.endpoint = None
            item.recovered = False
            return
    if not suffix_only and (foreign or task.global_gap or untrusted_predecessor) and local_proof:
        try:
            if foreign and task.count > 1 and task.first_local is not None:
                # A failed attempt's matching session stdout confirms the
                # endpoint, not a contribution for its first local increment.
                if task.local_base is not None and (not item.already_proven or item.failed):
                    base = task.local_base
                else:
                    base = task.first_local
            elif task.local_base is not None:
                base = task.local_base
            elif task.count == 1 and task.last_local is not None and task.end is not None:
                base = difference(task.end, task.last_local)
            elif task.count > 1 and task.first_local is not None:
                base = task.first_local
        except ValueError:
            item.diagnostic = "codex_rollout_attribution_gap"
            return
    if base is None:
        if not item.already_proven:
            item.diagnostic = "codex_rollout_unverified"
        elif foreign:
            item.diagnostic = "codex_rollout_attribution_gap"
        return
    try:
        if item.scope == "turn":
            demonstrated = _turn_rollout_amount(
                item,
                task,
                base=base,
                gap=foreign or task.global_gap or untrusted_predecessor,
                suffix_only=suffix_only,
            )
        elif suffix_only:
            demonstrated = difference(task.end, base)
        elif untrusted_predecessor:
            demonstrated = _demonstrated_local_increment(task)
        else:
            demonstrated = difference(endpoint, base)
    except ValueError:
        if item.scope == "turn" and not suffix_only:
            item.diagnostic = "codex_rollout_conflict"
            item.endpoint = None
        else:
            item.diagnostic = "codex_rollout_attribution_gap"
        return
    if demonstrated is None:
        item.diagnostic = "codex_rollout_attribution_gap"
        return
    if (
        item.scope == "turn"
        and not suffix_only
        and (foreign or task.global_gap or untrusted_predecessor)
        and task.last_local is not None
        and task.end is not None
        and demonstrated.input_tokens == task.last_local.input_tokens
        and demonstrated.output_tokens == task.last_local.output_tokens
    ):
        try:
            # Conservation requires the interval base to match the credited last increment.
            base = difference(task.end, task.last_local)
        except ValueError:
            item.diagnostic = "codex_rollout_attribution_gap"
            return
    if item.already_proven and item.scope == "turn" and item.endpoint is not None:
        try:
            item.endpoint = (
                reconcile_complete_turn_amount(item.endpoint, demonstrated)
                if foreign or task.global_gap or untrusted_predecessor
                else merge_snapshot(item.endpoint, demonstrated)
            )
        except ValueError:
            item.diagnostic = "codex_rollout_conflict"
            item.endpoint = None
            return
    closed = bool(task.closed and task.stop)
    complete = (
        closed
        and not foreign
        and not task.global_gap
        and not untrusted_predecessor
        and not (task.trailing_gap and task.count <= 0)
    )
    try:
        interval = RolloutInterval(
            session_key=frozen.session_key,
            turn_key=task.turn_key,
            prefix=task.prefix,
            prior=task.prior,
            start=task.start,
            stop=task.stop or task.measured_at or item.completed_at or task.start,
            count=count,
            first_local=first_local if count > 1 else None,
            base=base,
            end=task.end if item.scope == "turn" else endpoint,
            complete=complete,
            closed_after_gap=True
            if closed
            and (
                foreign
                or task.global_gap
                or untrusted_predecessor
                or (task.trailing_gap and task.count <= 0)
            )
            else None,
        )
    except ValueError:
        item.diagnostic = "codex_rollout_unverified"
        return
    if item.scope != "turn":
        item.local_increment = _matching_increment(task, demonstrated)
    item.rollout = interval
    item.recovered_end = interval.end
    coverage_gap = foreign or task.global_gap or untrusted_predecessor
    gap_code = (
        "codex_rollout_global_gap"
        if task.global_gap
        else "codex_rollout_attribution_gap"
        if coverage_gap
        else None
    )
    if item.already_proven:
        if item.scope != "turn":
            item.endpoint = endpoint
        if coverage_gap and not local_proof:
            item.diagnostic = gap_code
        return
    if item.scope == "turn":
        item.endpoint = demonstrated
        item.closed = interval.endpoint_closed
        item.recovered = True
        item.diagnostic = gap_code
        return
    item.endpoint = endpoint
    item.closed = interval.endpoint_closed
    item.recovered = True
    item.diagnostic = gap_code if coverage_gap and not local_proof else None
    del demonstrated


def _demonstrated_local_increment(task: RecoveredTask) -> ProviderNativeUsage | None:
    if task.end is None or task.count <= 0:
        return None
    if task.count == 1 and task.last_local is not None:
        # Direct evidence can include categories absent from both endpoints.
        return task.last_local
    if task.local_base is not None:
        try:
            return difference(task.end, task.local_base)
        except ValueError:
            return None
    if task.count > 1 and task.first_local is not None:
        try:
            return difference(task.end, task.first_local)
        except ValueError:
            return None
    return None


def _has_local_proof(task: RecoveredTask) -> bool:
    increment = _demonstrated_local_increment(task)
    return increment is not None


def _matching_increment(
    task: RecoveredTask, amount: ProviderNativeUsage
) -> ProviderNativeUsage | None:
    """Match validated input/output counts, independently of optional categories."""
    last = task.last_local
    if (
        last is not None
        and last.input_tokens == amount.input_tokens
        and last.output_tokens == amount.output_tokens
    ):
        return last
    return None


def _turn_rollout_amount(
    item: RecoveryAttempt,
    task: RecoveredTask,
    *,
    base: ProviderNativeUsage | None = None,
    gap: bool = False,
    suffix_only: bool = False,
) -> ProviderNativeUsage | None:
    if task.end is None:
        return None
    chosen = base if base is not None else task.base
    if chosen is None and item.bootstrap:
        chosen = _zero()
    amount: ProviderNativeUsage | None
    if suffix_only:
        # Only the previously validated suffix can establish this amount.
        assert base is not None
        amount = difference(task.end, base)
    elif gap or task.global_gap or chosen is None:
        # After a genuine gap, keep every independently corroborated local
        # increment. The first last-usage proof can precede the first checkpoint.
        amount = _demonstrated_local_increment(task)
        if amount is None:
            amount = task.last_local
    else:
        try:
            amount = difference(task.end, chosen)
        except ValueError:
            amount = _demonstrated_local_increment(task)
        else:
            if (
                item.already_proven
                and item.endpoint is not None
                and _matching_increment(task, amount) is None
                and _matching_increment(task, item.endpoint) is not None
            ):
                # The session jump may include other work, but the turn must
                # cover every locally proven token, including earlier increments.
                local = _demonstrated_local_increment(task)
                if local is not None:
                    amount = reconcile_complete_turn_amount(item.endpoint, local)
    if amount is None:
        return None
    # A final increment can supply categories only for the exact span it proves.
    direct = _matching_increment(task, amount)
    return merge_snapshot(amount, direct) if direct is not None else amount


def _foreign_before(current: RecoveredTask, tasks: list[RecoveredTask]) -> bool:
    for task in tasks:
        if task.turn_key == current.turn_key:
            continue
        if task.prefix.size < current.prefix.size and (
            task.stop is None or current.start is None or task.stop <= current.start
        ):
            return True
    return False


def _surrounding_gap(
    item: RecoveryAttempt,
    task: RecoveredTask,
    chain: list[RecoveryAttempt],
    tasks: list[RecoveredTask],
    matched: dict[str, RecoveredTask],
) -> bool:
    previous = _previous_matched(item, chain, matched)
    if previous is not None and _foreign_between(previous, task, tasks):
        return True
    if previous is not None and _unmatched_between(item, chain, matched):
        return True
    previous_item = _previous_attempt(item, chain)
    if previous_item is not None and previous is None:
        return True
    if item.bootstrap and _foreign_before(task, tasks):
        return True
    # Trailing activity after a counted close does not rewrite that interval.
    return bool(task.trailing_gap and task.count <= 0)


def _unmatched_between(
    item: RecoveryAttempt,
    chain: list[RecoveryAttempt],
    matched: dict[str, RecoveredTask],
) -> bool:
    previous_order = None
    for other in chain:
        if other.causal_order >= item.causal_order:
            break
        if other.attempt_id in matched:
            previous_order = other.causal_order
    if previous_order is None:
        return False
    return any(
        previous_order < other.causal_order < item.causal_order and other.attempt_id not in matched
        for other in chain
    )


def _foreign_between(
    previous: RecoveredTask, current: RecoveredTask, tasks: list[RecoveredTask]
) -> bool:
    for task in tasks:
        if task.turn_key in {previous.turn_key, current.turn_key}:
            continue
        if _task_after(previous, task) and _task_after(task, current):
            return True
    return False


def _previous_attempt(
    item: RecoveryAttempt, chain: list[RecoveryAttempt]
) -> RecoveryAttempt | None:
    if not item.previous_attempt_id:
        return None
    return next((other for other in chain if other.attempt_id == item.previous_attempt_id), None)


def _preserve_closed_endpoint(
    item: RecoveryAttempt,
    task: RecoveredTask,
    frozen: FrozenSessionRollout,
    *,
    diagnostic: str,
) -> None:
    item.closed = True
    item.recovered = False
    item.diagnostic = diagnostic
    if item.scope == "turn":
        # A stored session cumulative is a boundary, not a turn contribution.
        item.endpoint = None
        item.recovered_end = task.end
        return
    end = task.end
    if end is None:
        return
    item.endpoint = end
    # A discontinuity preserves only the close. The original parser base
    # and earlier checkpoints cannot substantiate any part of this interval.
    endpoint_only = diagnostic == "codex_counter_discontinuity"
    base = end if endpoint_only else task.base
    if base is None and item.bootstrap:
        base = _zero()
    if base is None:
        return
    try:
        item.rollout = RolloutInterval(
            session_key=frozen.session_key,
            turn_key=task.turn_key,
            prefix=task.prefix,
            prior=task.prior,
            start=task.start,
            stop=task.stop or task.measured_at or item.completed_at or task.start,
            count=1 if endpoint_only else task.count,
            first_local=task.first_local if not endpoint_only and task.count > 1 else None,
            base=base,
            end=end,
            complete=False,
            closed_after_gap=True,
        )
        item.recovered_end = end
    except ValueError:
        item.rollout = None


def _attempt_floor_candidate(item: RecoveryAttempt) -> ProviderNativeUsage | None:
    if item.rollback_floor is not None:
        return item.rollback_floor
    if item.recovered_end is not None:
        return item.recovered_end
    if item.endpoint is not None and item.closed:
        return item.endpoint
    if item.rollout is not None:
        return item.rollout.end
    return None


def _note_chain_state(
    item: RecoveryAttempt, floor_state: ChainState, close_state: ChainState
) -> None:
    if item.scope == "turn":
        floor_state.note_turn_amount(item.endpoint)
        close_candidate = (
            floor_state.turn_sum if item.closed and item.endpoint is not None else None
        )
    else:
        candidate = (
            item.recovered_end
            or item.endpoint
            or (item.rollout.end if item.rollout is not None else None)
        )
        floor_state.note_session_point(candidate)
        close_candidate = _attempt_floor_candidate(item)
    if close_candidate is None:
        close_state.note_gap()
        return
    if close_state.crossing(close_candidate):
        close_state.note_gap()
        return
    if item.closed or item.recovered_end is not None or item.endpoint is not None:
        close_state.note_close(
            close_candidate,
            complete=item.scope != "turn" or close_state.continuous,
        )
    else:
        close_state.floor = stronger_floor(close_state.floor, close_candidate)


def _compatible_session_baseline(
    baseline: ProviderNativeUsage, end: ProviderNativeUsage | None
) -> bool:
    if end is None:
        return False
    return compatible_advance(baseline, end)


def _baseline_is_older(current: ProviderNativeUsage, candidate: ProviderNativeUsage) -> bool:
    try:
        if not compatible_advance(current, candidate):
            return False
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            start, finish = getattr(current, name), getattr(candidate, name)
            if start is not None and finish is not None and finish > start:
                return True
        return False
    except ValueError:
        return False


def _zero() -> ProviderNativeUsage:
    return ProviderNativeUsage(
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=None,
        cache_write_tokens=None,
        total_tokens=0,
        reasoning_tokens=None,
        cached_input_tokens=0,
        cache_write_input_tokens=0,
        reasoning_output_tokens=0,
    )
