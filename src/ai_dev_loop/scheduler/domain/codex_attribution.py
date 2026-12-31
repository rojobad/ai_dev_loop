"""Pure Codex attribution decisions shared by capture and recovery."""

from __future__ import annotations

from dataclasses import dataclass, field

from ai_dev_loop.scheduler.domain.codex_usage import difference, merge_snapshot
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage


class AttributionGap(ValueError):
    """Authenticated counters cannot support a unique local contribution."""


def category_counts(usage: ProviderNativeUsage) -> dict[str, int]:
    """Known categories and their complements must each fit the measured span."""
    inputs, outputs = usage.input_tokens, usage.output_tokens
    if inputs is None or outputs is None:
        return {}
    read, write = usage.cached_input_tokens, usage.cache_write_input_tokens
    reasoning = usage.reasoning_output_tokens
    counts: dict[str, int] = {}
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


def joint_cache_fits(
    point: ProviderNativeUsage | None,
    *,
    floor: ProviderNativeUsage | None = None,
    complements: dict[str, int] | None = None,
) -> bool:
    """Retained read and write lower bounds must fit together inside inputs."""
    if point is None or point.input_tokens is None:
        return True
    inputs = point.input_tokens
    read = point.cached_input_tokens
    write = point.cache_write_input_tokens
    if floor is not None:
        if read is None:
            read = floor.cached_input_tokens
        if write is None:
            write = floor.cache_write_input_tokens
    if complements:
        neither = complements.get("neither_read_nor_write")
        other_read = complements.get("other_than_read")
        other_write = complements.get("other_than_write")
        if write is None and other_write is not None and read is not None:
            write = max(0, inputs - other_write - (point.cached_input_tokens or 0))
        if read is None and other_read is not None and write is not None:
            read = max(0, inputs - other_read - (point.cache_write_input_tokens or 0))
        if (
            neither is not None
            and read is not None
            and write is not None
            and read + write + neither > inputs
        ):
            return False
    if read is not None and write is not None and read + write > inputs:
        return False
    if read is not None and read > inputs:
        return False
    return not (write is not None and write > inputs)


def increment_fits(
    last: ProviderNativeUsage,
    *,
    end: ProviderNativeUsage,
    span: ProviderNativeUsage | None,
) -> None:
    """A local increment must fit the absolute endpoint and any known span."""
    try:
        difference(end, last)
        if span is not None:
            difference(span, last)
    except ValueError as exc:
        raise AttributionGap from exc
    if not joint_cache_fits(last) or (span is not None and not joint_cache_fits(span)):
        raise AttributionGap
    if not joint_cache_fits(end):
        raise AttributionGap


def totals_advance(floor: ProviderNativeUsage | None, current: ProviderNativeUsage | None) -> bool:
    """Input, output and total may stay or grow. Categories are lower bounds."""
    if current is None:
        return False
    if floor is None:
        return True
    for name in ("input_tokens", "output_tokens", "total_tokens"):
        start, end = getattr(floor, name), getattr(current, name)
        if start is not None and end is not None and end < start:
            return False
    return True


def compatible_advance(
    floor: ProviderNativeUsage | None,
    current: ProviderNativeUsage | None,
    complements: dict[str, int] | None = None,
) -> bool:
    return totals_advance(floor, current) and categories_fit_floor(floor, current, complements)


def add_usage(
    left: ProviderNativeUsage | None, right: ProviderNativeUsage | None
) -> ProviderNativeUsage | None:
    if right is None:
        return left
    if left is None:
        return right

    def add(first: int | None, second: int | None) -> int | None:
        if first is None or second is None:
            return None
        return first + second

    return ProviderNativeUsage(
        input_tokens=add(left.input_tokens, right.input_tokens),
        output_tokens=add(left.output_tokens, right.output_tokens),
        cache_read_tokens=add(left.cache_read_tokens, right.cache_read_tokens),
        cache_write_tokens=add(left.cache_write_tokens, right.cache_write_tokens),
        total_tokens=add(left.total_tokens, right.total_tokens),
        reasoning_tokens=add(left.reasoning_tokens, right.reasoning_tokens),
        cached_input_tokens=add(left.cached_input_tokens, right.cached_input_tokens),
        cache_write_input_tokens=add(left.cache_write_input_tokens, right.cache_write_input_tokens),
        reasoning_output_tokens=add(left.reasoning_output_tokens, right.reasoning_output_tokens),
    )


def preserve_known_categories(
    floor: ProviderNativeUsage | None, candidate: ProviderNativeUsage | None
) -> ProviderNativeUsage | None:
    """Keep proven category lower bounds across a sparse advancing snapshot."""
    if candidate is None:
        return floor
    if floor is None:
        return candidate
    raw = candidate.model_dump()
    pairs = (
        ("cached_input_tokens", "input_tokens"),
        ("cache_write_input_tokens", "input_tokens"),
        ("reasoning_output_tokens", "output_tokens"),
    )
    for category, total_name in pairs:
        known = getattr(floor, category)
        observed = getattr(candidate, category)
        ceiling = getattr(candidate, total_name)
        if known is None:
            continue
        if observed is not None and observed < known:
            raise AttributionGap
        if observed is None and ceiling is not None and known <= ceiling:
            raw[category] = known
    preserved = ProviderNativeUsage.model_validate(raw)
    return preserved


def stronger_floor(
    floor: ProviderNativeUsage | None, candidate: ProviderNativeUsage | None
) -> ProviderNativeUsage | None:
    if candidate is None:
        return floor
    if floor is None:
        return candidate
    if compatible_advance(floor, candidate):
        try:
            preserved = preserve_known_categories(floor, candidate)
        except AttributionGap:
            return floor
        if preserved is None:
            return floor
        candidate = preserved
        advanced = False
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            start, end = getattr(floor, name), getattr(candidate, name)
            if start is not None and end is not None and end > start:
                advanced = True
                break
        if advanced:
            return candidate
        raw = floor.model_dump()
        for name, value in candidate.model_dump(exclude_none=True).items():
            known = raw.get(name)
            if known is None:
                raw[name] = value
            elif name in {
                "cached_input_tokens",
                "cache_write_input_tokens",
                "reasoning_output_tokens",
            }:
                raw[name] = max(known, value)
        try:
            return ProviderNativeUsage.model_validate(raw)
        except ValueError:
            return floor
    return floor


def complement_bounds(usage: ProviderNativeUsage | None) -> dict[str, int]:
    """Exact category observations also prove a lower bound on the complement."""
    if usage is None:
        return {}
    counts = category_counts(usage)
    bounds: dict[str, int] = {}
    for name in ("other_than_read", "other_than_write", "neither_read_nor_write", "other_output"):
        if name in counts:
            bounds[name] = counts[name]
    return bounds


def merge_complements(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    merged = dict(left or {})
    for name, value in (right or {}).items():
        merged[name] = max(merged.get(name, 0), value)
    return merged


def complements_fit(
    complements: dict[str, int] | None, current: ProviderNativeUsage | None
) -> bool:
    if not complements or current is None:
        return True
    available = category_counts(current)
    for name, needed in complements.items():
        if name in available and available[name] < needed:
            return False
    return True


def categories_fit_floor(
    floor: ProviderNativeUsage | None,
    current: ProviderNativeUsage | None,
    complements: dict[str, int] | None = None,
) -> bool:
    if current is None:
        return True
    if not joint_cache_fits(current, floor=floor, complements=complements):
        return False
    if floor is not None:
        try:
            preserved = preserve_known_categories(floor, current)
        except (AttributionGap, ValueError):
            return False
        if preserved is not None and not joint_cache_fits(
            preserved, floor=floor, complements=complements
        ):
            return False
    return complements_fit(complements, current)


def independent_suffix(
    checkpoints: tuple[ProviderNativeUsage, ...] | list[ProviderNativeUsage],
    floor: ProviderNativeUsage | None,
) -> tuple[ProviderNativeUsage | None, int]:
    """Keep only the trailing checkpoints that sit entirely beyond the floor."""
    if floor is None or not checkpoints:
        return None, 0
    kept: list[ProviderNativeUsage] = []
    for point in reversed(checkpoints):
        if not compatible_advance(floor, point) or not categories_fit_floor(floor, point):
            break
        kept.append(point)
    kept.reverse()
    if not kept:
        return None, 0
    return kept[0], len(kept)


def crossed_floor(
    checkpoints: tuple[ProviderNativeUsage, ...] | list[ProviderNativeUsage],
    floor: ProviderNativeUsage | None,
) -> bool:
    if floor is None:
        return False
    return any(not compatible_advance(floor, point) for point in checkpoints)


def internal_crossing_floor(
    checkpoints: tuple[ProviderNativeUsage, ...] | list[ProviderNativeUsage],
    floor: ProviderNativeUsage | None,
) -> ProviderNativeUsage | None:
    """Return the demonstrated floor at the last in-task rollback, if any."""
    demonstrated = floor
    crossed: ProviderNativeUsage | None = None
    for point in checkpoints:
        if demonstrated is not None and not compatible_advance(demonstrated, point):
            crossed = demonstrated
            continue
        if crossed is None or compatible_advance(crossed, point):
            demonstrated = stronger_floor(demonstrated, point)
    return crossed


def enrich_origin(
    base: ProviderNativeUsage | None, origin: ProviderNativeUsage | None
) -> ProviderNativeUsage | None:
    """Carry predecessor categories onto a comparable origin with the same totals."""
    if base is None:
        return origin
    if origin is None:
        return base
    if base.input_tokens != origin.input_tokens or base.output_tokens != origin.output_tokens:
        return base
    try:
        return merge_snapshot(base, origin)
    except ValueError:
        return base


@dataclass(frozen=True)
class SpanConstraint:
    """Category constraints that belong to one causal advance."""

    start: ProviderNativeUsage | None
    end: ProviderNativeUsage
    minima: dict[str, int]
    last: ProviderNativeUsage | None = None


def _check_counts(available: dict[str, int], needed: dict[str, int]) -> None:
    for name, value in needed.items():
        if name in available and available[name] < value:
            raise AttributionGap


_CONSTRAINT_VISITS = 0


def reset_constraint_visits() -> None:
    global _CONSTRAINT_VISITS
    _CONSTRAINT_VISITS = 0


def constraint_visits() -> int:
    return _CONSTRAINT_VISITS


def _visit(visit: object) -> None:
    global _CONSTRAINT_VISITS
    _CONSTRAINT_VISITS += 1
    if callable(visit):
        visit()


def _comparable_advance(
    previous: ProviderNativeUsage | None, current: ProviderNativeUsage | None
) -> bool:
    if previous is None or current is None:
        return True
    return totals_advance(previous, current)


def _span_delta(
    start: ProviderNativeUsage | None, end: ProviderNativeUsage
) -> ProviderNativeUsage | None:
    if start is None:
        return end
    try:
        return difference(end, start)
    except ValueError:
        return None


def _category_floor(floor: ProviderNativeUsage | None) -> dict[str, int]:
    # A floor can retain categories from different checkpoints. The
    # complements of its input/output totals are therefore not observations.
    if floor is None:
        return {}
    return {
        name: count
        for name, count in category_counts(floor).items()
        if name in {"read", "write", "reasoning"}
    }


def _check_point(point: ProviderNativeUsage, bounds: dict[str, int]) -> None:
    """Apply exact measurements only after checking all preceding minima."""
    measured = category_counts(point)
    _check_counts(measured, bounds)
    bounds.update(measured)
    read = bounds.get("read", 0)
    write = bounds.get("write", 0)
    inputs, outputs = point.input_tokens, point.output_tokens
    if inputs is not None and (
        read + write + bounds.get("neither_read_nor_write", 0) > inputs
        or read + bounds.get("other_than_read", 0) > inputs
        or write + bounds.get("other_than_write", 0) > inputs
    ):
        raise AttributionGap
    if outputs is not None and bounds.get("reasoning", 0) + bounds.get("other_output", 0) > outputs:
        raise AttributionGap


def revalidate_spans(
    spans: tuple[SpanConstraint, ...] | list[SpanConstraint],
    *,
    origin: ProviderNativeUsage | None,
    endpoint: ProviderNativeUsage,
    visit: object = None,
    floor: ProviderNativeUsage | None = None,
) -> None:
    """Fold one minimum per category and advance, including sparse checkpoints."""
    bounds = category_counts(origin) if origin is not None else {}
    retained = _category_floor(floor)
    for name, value in retained.items():
        bounds[name] = max(bounds.get(name, 0), value)
    previous = origin
    for span in spans:
        _visit(visit)
        comparable = _comparable_advance(previous, span.end) and _comparable_advance(
            span.start, span.end
        )
        if not comparable:
            # A counter reset starts a new range. Its first measurement
            # already includes the increment at that checkpoint.
            bounds.clear()
        delta = _span_delta(span.start if comparable else None, span.end)
        local = dict(span.minima)
        if span.last is not None:
            increment_fits(
                span.last,
                end=span.end,
                span=delta if comparable and span.start is not None else None,
            )
            # last and minima describe the same interval, not two charges.
            for name, value in category_counts(span.last).items():
                local[name] = max(local.get(name, 0), value)
        if delta is not None:
            _check_counts(category_counts(delta), local)
        for name, value in local.items():
            bounds[name] = bounds.get(name, 0) + value
        _check_point(span.end, bounds)
        previous = span.end

    # stdout can supply a category absent from the last checkpoint. It
    # refines that checkpoint without consuming another interval.
    _visit(visit)
    # Never restore an earlier floor across a counter reset. The chain
    # still checks continuity separately from this local measurement.
    if totals_advance(floor, endpoint):
        for name, value in retained.items():
            bounds[name] = max(bounds.get(name, 0), value)
    _check_point(endpoint, bounds)


def same_point(previous: ProviderNativeUsage, current: ProviderNativeUsage) -> bool:
    """Same causal totals. An omitted total_tokens does not create a new point."""
    if (
        previous.input_tokens != current.input_tokens
        or previous.output_tokens != current.output_tokens
    ):
        return False
    if previous.total_tokens is None or current.total_tokens is None:
        return True
    return previous.total_tokens == current.total_tokens


def merge_same_point(
    previous: ProviderNativeUsage, current: ProviderNativeUsage
) -> ProviderNativeUsage:
    """Same totals with conflicting categories are a conflict, not a rollback."""
    try:
        return merge_snapshot(previous, current)
    except ValueError as exc:
        raise AttributionGap from exc


def revalidate_enriched_point(
    end: ProviderNativeUsage,
    stdout: ProviderNativeUsage | None,
    *,
    base: ProviderNativeUsage | None,
    last: ProviderNativeUsage | None,
    minima: dict[str, int] | None = None,
    previous: ProviderNativeUsage | None = None,
    origin: ProviderNativeUsage | None = None,
    spans: tuple[SpanConstraint, ...] | list[SpanConstraint] | None = None,
    visit: object = None,
    floor: ProviderNativeUsage | None = None,
) -> ProviderNativeUsage:
    """Merge stdout into the absolute endpoint and recheck every retained constraint."""
    enriched = end if stdout is None else merge_snapshot(end, stdout)
    comparable = previous if previous is not None else enrich_origin(base, origin)
    span = None
    if comparable is not None:
        try:
            span = difference(enriched, comparable)
        except ValueError:
            # An origin that cannot describe this endpoint is a continuity
            # question, not a stdout contradiction of the absolute snapshot.
            span = None
    else:
        span = enriched
    available = category_counts(enriched)
    span_available = category_counts(span) if span is not None else {}
    origin_span = None
    comparable_origin = enrich_origin(base, origin)
    if comparable_origin is not None:
        try:
            origin_span = difference(enriched, comparable_origin)
        except ValueError:
            origin_span = None
    origin_available = category_counts(origin_span) if origin_span is not None else {}
    for name, needed in (minima or {}).items():
        if name in available and available[name] < needed:
            raise AttributionGap
        if spans is None and name in span_available and span_available[name] < needed:
            raise AttributionGap
        if name in origin_available and origin_available[name] < needed:
            raise AttributionGap
    if last is not None:
        increment_fits(
            last,
            end=enriched,
            span=None if comparable is None or span is None else span,
        )
        last_counts = category_counts(last)
        for name, needed in last_counts.items():
            if spans is None and name in span_available and span_available[name] < needed:
                raise AttributionGap
            if name in origin_available and origin_available[name] < needed:
                raise AttributionGap
            if name in available and available[name] < needed:
                raise AttributionGap
    if spans:
        enriched_spans = list(spans)
        if enriched_spans:
            last_span = enriched_spans[-1]
            try:
                last_end = merge_snapshot(last_span.end, enriched)
            except ValueError:
                last_end = enriched
            enriched_spans[-1] = SpanConstraint(
                last_span.start, last_end, last_span.minima, last_span.last
            )
        revalidate_spans(
            enriched_spans,
            origin=comparable_origin,
            endpoint=enriched,
            visit=visit,
            floor=floor,
        )
    if floor is not None and not joint_cache_fits(enriched, floor=floor):
        raise AttributionGap
    return enriched


@dataclass
class PointEvidence:
    """Combine notices that share one task checkpoint, independent of order."""

    previous: ProviderNativeUsage | None
    end: ProviderNativeUsage
    last: ProviderNativeUsage | None = None
    conflict: bool = False
    minima: dict[str, int] = field(default_factory=dict)
    sparse: dict[tuple[int, int, int | None | str, str], int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.observe(self.end, self.last, initial=True)

    def _retain_constraints(self, last: ProviderNativeUsage) -> None:
        counts = category_counts(last)
        if ("read" in counts) != ("write" in counts):
            inputs, outputs = last.input_tokens, last.output_tokens
            if inputs is None or outputs is None:
                raise AttributionGap
            reason = last.reasoning_output_tokens
            own, other = ("read", "write") if "read" in counts else ("write", "read")
            for match in ("any",) if reason is None else (None, reason):
                complement = self.sparse.get((inputs, outputs, match, other))
                if complement is not None:
                    remaining = inputs - counts[own] - complement
                    if remaining >= 0:
                        counts["neither_read_nor_write"] = max(
                            remaining, counts.get("neither_read_nor_write", 0)
                        )
            for group in (reason, "any"):
                key = (inputs, outputs, group, own)
                self.sparse[key] = min(counts[own], self.sparse.get(key, inputs))
        for name, value in counts.items():
            self.minima[name] = max(self.minima.get(name, 0), value)

    def _span(self, end: ProviderNativeUsage) -> ProviderNativeUsage:
        if self.previous is None:
            return end
        try:
            return difference(end, self.previous)
        except ValueError as exc:
            raise AttributionGap from exc

    def _revalidate(self) -> None:
        span = self._span(self.end)
        for source in (self.end, span):
            available = category_counts(source)
            for name, needed in self.minima.items():
                if name in available and available[name] < needed:
                    raise AttributionGap
        if self.last is not None and not self.conflict:
            increment_fits(
                self.last, end=self.end, span=span if self.previous is not None else None
            )

    def observe(
        self,
        end: ProviderNativeUsage,
        last: ProviderNativeUsage | None,
        *,
        initial: bool = False,
    ) -> None:
        if not initial:
            try:
                self.end = merge_snapshot(self.end, end)
            except ValueError as exc:
                raise AttributionGap from exc
        span = self._span(self.end)
        carried = (
            self.previous is not None
            and not (span.input_tokens or span.output_tokens)
            and last is not None
            and (last.input_tokens or last.output_tokens)
        )
        if carried:
            self._revalidate()
            return
        if last is not None:
            increment_fits(last, end=self.end, span=span if self.previous is not None else None)
            self._retain_constraints(last)
        self._revalidate()
        if self.conflict:
            return
        if self.last is None:
            self.last = last
            return
        if last is None:
            return
        try:
            self.last = merge_snapshot(self.last, last)
        except ValueError:
            self.conflict = True
            self.last = None
            self._revalidate()
            return
        increment_fits(self.last, end=self.end, span=span if self.previous is not None else None)

    def local_base(self) -> ProviderNativeUsage | None:
        if self.last is None or self.conflict:
            return None
        if not (self.last.input_tokens or self.last.output_tokens):
            return None
        try:
            return difference(self.end, self.last)
        except ValueError as exc:
            raise AttributionGap from exc


@dataclass
class ChainState:
    """Demonstrated floor, reusable close and continuity for one causal chain."""

    floor: ProviderNativeUsage | None = None
    close: ProviderNativeUsage | None = None
    continuous: bool = True
    turn_sum: ProviderNativeUsage | None = None
    complements: dict[str, int] = field(default_factory=dict)

    def _note_complements(self, point: ProviderNativeUsage | None) -> None:
        self.complements = merge_complements(self.complements, complement_bounds(point))

    def note_gap(self) -> None:
        self.continuous = False

    def note_contribution(self, end: ProviderNativeUsage | None) -> None:
        self.floor = stronger_floor(self.floor, end)
        if end is not None and compatible_advance(self.floor, end, self.complements):
            self.close = end
            self.continuous = True
            self._note_complements(end)

    def note_close(self, end: ProviderNativeUsage | None, *, complete: bool = True) -> bool:
        if end is None or not compatible_advance(self.floor, end, self.complements):
            self.continuous = False
            return False
        if not self.continuous:
            # A later compatible session close can restore continuity. An
            # incomplete turn sum after a genuine gap remains a floor only.
            self.floor = stronger_floor(self.floor, end)
            self._note_complements(end)
            if not complete:
                return False
        self.close = end
        self.floor = stronger_floor(self.floor, end)
        self.continuous = True
        self._note_complements(end)
        return True

    def crossing(self, point: ProviderNativeUsage | None) -> bool:
        return point is not None and (
            (self.floor is not None and not compatible_advance(self.floor, point, self.complements))
            or not complements_fit(self.complements, point)
        )

    def note_turn_amount(self, amount: ProviderNativeUsage | None) -> None:
        if amount is None:
            self.note_gap()
            return
        self.turn_sum = add_usage(self.turn_sum, amount)
        self.floor = stronger_floor(self.floor, self.turn_sum)

    def note_session_point(self, point: ProviderNativeUsage | None) -> None:
        if point is None:
            self.note_gap()
            return
        if self.crossing(point) or not categories_fit_floor(self.floor, point, self.complements):
            self.note_gap()
            return
        self.floor = stronger_floor(self.floor, point)
        self._note_complements(point)
        if self.turn_sum is None or compatible_advance(self.turn_sum, point):
            self.turn_sum = stronger_floor(self.turn_sum, point)


def stdout_scope(scope: str, observations: tuple[str, ...] | list[str]) -> str | None:
    """Stdout counters own the comparable scope. Rollout-only storage does not."""
    if observations and scope in {"turn", "session"}:
        return scope
    return None


def scopes_conflict(
    previous_scope: str,
    previous_observations: tuple[str, ...] | list[str],
    current_scope: str,
    current_observations: tuple[str, ...] | list[str],
    *,
    previous_closed: bool = True,
) -> bool:
    previous = stdout_scope(previous_scope, previous_observations)
    current = stdout_scope(current_scope, current_observations)
    if previous is not None and current is not None and previous != current:
        return True
    return (
        previous is None
        and previous_scope == "session"
        and current == "turn"
        and not previous_closed
    )


def copy_chain_state(state: ChainState) -> ChainState:
    return ChainState(
        floor=state.floor,
        close=state.close,
        continuous=state.continuous,
        turn_sum=state.turn_sum,
        complements=dict(state.complements),
    )


def observe_chain_point(
    state: ChainState,
    *,
    scope: str,
    observations: tuple[str, ...] | list[str],
    value: ProviderNativeUsage | None,
    rollout_end: ProviderNativeUsage | None,
    contribution: ProviderNativeUsage | None,
    closed: bool | None = None,
) -> None:
    """Advance the session-comparable floor without treating a gap as zero."""
    if stdout_scope(scope, observations) == "turn":
        state.note_turn_amount(contribution if contribution is not None else value)
        if closed is True and state.turn_sum is not None:
            state.note_close(state.turn_sum, complete=state.continuous)
        elif closed is False:
            state.note_gap()
        return
    candidate = value if value is not None else rollout_end
    state.note_session_point(candidate)
    if closed is True and candidate is not None:
        state.note_close(candidate)
    elif closed is False:
        state.note_gap()


def reusable_close(
    *,
    scope: str,
    closed: bool,
    rollout_end: ProviderNativeUsage | None,
    value: ProviderNativeUsage | None,
    state: ChainState,
) -> ProviderNativeUsage | None:
    """Return a complete predecessor close. A demonstrated floor alone is not an origin."""
    if rollout_end is not None:
        return rollout_end
    if scope != "turn":
        return value
    if closed and state.continuous:
        if state.close is not None:
            return state.close
        if (
            state.turn_sum is not None
            and state.floor is not None
            and compatible_advance(state.turn_sum, state.floor)
            and compatible_advance(state.floor, state.turn_sum)
        ):
            return state.turn_sum
        return state.turn_sum
    return None
