"""Immutable Codex attribution. Only authenticated boundaries enter the arithmetic."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_dev_loop.scheduler.domain.token_usage import (
    NormalizedUsage,
    ProviderNativeUsage,
    PublishedUsageContribution,
    UsageObservationV1,
    UsageRole,
    UsageStage,
    normalize_codex_usage,
)
from ai_dev_loop.scheduler.domain.usage_facts import assert_counter_payload, canonical_sha256

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Scope = Literal["session", "turn", "unverified"]


def session_key(session_id: str) -> str:
    """A Codex identity is global even when two roles claim it."""
    return canonical_sha256(["codex", session_id])


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def digest(self) -> str:
        return canonical_sha256(self.model_dump(mode="json"))


class CodexContribution(_Payload):
    provider: Literal["codex"] = "codex"
    availability: Literal["known", "partial"]
    native: ProviderNativeUsage
    normalized: NormalizedUsage

    @model_validator(mode="after")
    def check(self) -> CodexContribution:
        if _normalize(self.native) != self.normalized:
            raise ValueError("inconsistent contribution")
        return self


class RolloutPrefix(_Payload):
    size: int = Field(gt=0)
    sha256: Digest


class RolloutClosure(_Payload):
    """Explicitly identified task closed without a local counter."""

    turn_key: Digest
    prior: RolloutPrefix | None
    prefix: RolloutPrefix

    @model_validator(mode="after")
    def check(self) -> RolloutClosure:
        if self.prior and self.prior.size >= self.prefix.size:
            raise ValueError("missing task extension")
        return self


class RolloutInterval(_Payload):
    schema_version: Literal[1] = 1
    session_key: Digest
    turn_key: Digest
    prefix: RolloutPrefix
    prior: RolloutPrefix | None
    start: str
    stop: str
    count: int = Field(gt=0)
    first_local: ProviderNativeUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    local_increment: ProviderNativeUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    base: ProviderNativeUsage
    end: ProviderNativeUsage
    complete: bool
    # Older partial intervals do not establish a reusable endpoint.
    closed_after_gap: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def endpoint_closed(self) -> bool:
        return self.complete or self.closed_after_gap is True

    @model_validator(mode="after")
    def check(self) -> RolloutInterval:
        amount = difference(self.end, self.base)
        if self.local_increment is not None:
            difference(self.end, self.local_increment)
            merge_snapshot(amount, self.local_increment)
        if self.closed_after_gap and self.complete:
            raise ValueError("inconsistent interval coverage")
        if self.first_local is not None:
            if self.count < 2:
                raise ValueError("missing in-task extension")
            difference(self.first_local, self.base)
            difference(self.end, self.first_local)
        if self.prior and self.prior.size >= self.prefix.size:
            raise ValueError("missing rollout extension")
        return self


class StoppedRolloutV1(_Payload):
    """Protected cutoff, including a negative observation, for a stopped worker."""

    schema_version: Literal[1] = 1
    launch_digest: Digest
    stop: str
    usage_rollout: RolloutInterval | None = None
    usage_rollout_error: (
        Literal[
            "codex_rollout_budget",
            "codex_rollout_unverified",
            "codex_rollout_global_gap",
            "codex_rollout_attribution_gap",
            "codex_rollout_missing",
            "codex_rollout_unsafe",
            "codex_rollout_corrupt",
            "codex_rollout_conflict",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check(self) -> StoppedRolloutV1:
        if self.usage_rollout and (
            self.usage_rollout.stop != self.stop or self.usage_rollout_error
        ):
            raise ValueError("inconsistent stopped rollout")
        return self


class CodexBoundary(_Payload):
    schema_version: Literal[1] = 1
    attempt_id: str
    run_id: str
    dispatch_id: str
    fence: str | None
    envelope: Digest | None
    role: UsageRole
    stage: UsageStage
    session_key: Digest | None
    bootstrap: bool
    previous_attempt_id: str | None
    source_digest: Digest | None
    fact_digest: Digest
    observations: tuple[Digest, ...]
    evidence_digests: tuple[Digest, ...]
    ordinal: int = Field(ge=0)
    scope: Scope
    rollout: RolloutInterval | None = Field(default=None, exclude_if=lambda value: value is None)
    launch_digest: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    fallback_task: RolloutClosure | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    fallback_base: ProviderNativeUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # A partial stream may provide a measured prefix, never a resume baseline.
    value: ProviderNativeUsage | None
    first_snapshot: ProviderNativeUsage | None = None
    closed: bool
    diagnostic: str | None = Field(default=None, pattern=r"^codex_[a-z_]+$")

    @model_validator(mode="after")
    def check(self) -> CodexBoundary:
        if self.fallback_task and (
            not self.closed
            or not self.launch_digest
            or self.rollout
            or self.scope != "session"
            or self.bootstrap == bool(self.fallback_task.prior)
            or self.bootstrap == bool(self.fallback_base)
        ):
            raise ValueError("unbound stdout task")
        if self.fallback_base is not None:
            _normalize(self.fallback_base)
            if self.bootstrap or self.rollout or self.scope != "session" or not self.value:
                raise ValueError("invalid fallback baseline")
        if self.rollout is not None and (
            self.rollout.end != self.value
            or self.rollout.session_key != self.session_key
            or self.scope != "session"
            or not self.launch_digest
            or self.closed != self.rollout.endpoint_closed
        ):
            raise ValueError("invalid rollout boundary")
        if self.value is not None:
            _normalize(self.value)
            if (
                self.session_key is None
                or self.source_digest is None
                or (
                    not self.rollout
                    and (not self.envelope or not self.fence or not self.observations)
                )
                or not self.ordinal
                or self.scope == "unverified"
            ):
                raise ValueError("missing Codex usage evidence")
        elif self.closed:
            raise ValueError("missing closed endpoint")
        return self


class CodexRevision(_Payload):
    attribution_version: Literal["codex-delta-v1"] = "codex-delta-v1"
    normalization_version: Literal["provider-usage-v1"] = "provider-usage-v1"
    boundary_id: Digest
    previous_boundary_id: Digest | None
    coverage: Literal["complete", "partial", "unknown"]
    diagnostic: str | None = Field(pattern=r"^codex_[a-z_]+$")
    contribution: CodexContribution | None

    @model_validator(mode="after")
    def check(self) -> CodexRevision:
        if (self.coverage == "unknown") != (self.contribution is None):
            raise ValueError("invalid contribution coverage")
        if self.contribution and (self.coverage == "complete") != (
            self.contribution.availability == "known"
        ):
            raise ValueError("invalid contribution availability")
        return self


def _normalize(native: ProviderNativeUsage) -> NormalizedUsage:
    raw = native.model_dump()
    assert_counter_payload(raw)
    _, normalized = normalize_codex_usage(raw)
    assert_counter_payload(normalized.model_dump())
    if any(
        x is not None
        for x in (native.cache_read_tokens, native.cache_write_tokens, native.reasoning_tokens)
    ):
        raise ValueError("unexpected Codex categories")
    if (native.cache_write_input_tokens or 0) + (native.cached_input_tokens or 0) > (
        native.input_tokens or 0
    ):
        raise ValueError("contradictory cache counters")
    return normalized


def merge_snapshot(left: ProviderNativeUsage, right: ProviderNativeUsage) -> ProviderNativeUsage:
    """Combine compatible evidence for the same session endpoint, preserving zero."""
    _normalize(left)
    _normalize(right)
    raw = left.model_dump()
    for name, value in right.model_dump(exclude_none=True).items():
        if raw[name] is not None and raw[name] != value:
            raise ValueError("conflicting Codex snapshots")
        raw[name] = value
    merged = ProviderNativeUsage.model_validate(raw)
    _normalize(merged)
    return merged


def reconcile_complete_turn_amount(
    proven: ProviderNativeUsage, demonstrated: ProviderNativeUsage
) -> ProviderNativeUsage:
    """Keep complete turn stdout when a partial local proof is a compatible subset."""
    try:
        return merge_snapshot(proven, demonstrated)
    except ValueError:
        same_totals = (
            proven.input_tokens == demonstrated.input_tokens
            and proven.output_tokens == demonstrated.output_tokens
            and proven.total_tokens == demonstrated.total_tokens
        )
        if same_totals:
            raise ValueError("conflicting Codex snapshots") from None
        residual = difference(proven, demonstrated)
        _normalize(residual)
        return proven


def difference(current: ProviderNativeUsage, previous: ProviderNativeUsage) -> ProviderNativeUsage:
    _normalize(previous)
    _normalize(current)
    raw = {}
    for name, end in current.model_dump().items():
        start = getattr(previous, name)
        raw[name] = None if start is None or end is None else end - start
    result = ProviderNativeUsage.model_validate(raw)
    _normalize(result)
    return result


def endpoint(values: list[ProviderNativeUsage], scope: Scope) -> ProviderNativeUsage:
    """Session events are successive snapshots. Turn events are independent."""
    if not values or scope == "unverified":
        raise ValueError("missing counter evidence")
    for value in values:
        _normalize(value)
    if scope == "session":
        for prior, current in zip(values, values[1:], strict=False):
            difference(current, prior)
        return values[-1]
    raw = {}
    for name in ProviderNativeUsage.model_fields:
        counters = [getattr(value, name) for value in values]
        raw[name] = None if None in counters else sum(counters)
    total = ProviderNativeUsage.model_validate(raw)
    _normalize(total)
    return total


def _previous_endpoint_ready(previous: CodexBoundary | None) -> bool:
    if previous is None or not previous.value or not previous.closed:
        return False
    return previous.diagnostic in {
        None,
        "codex_rollout_global_gap",
        "codex_rollout_attribution_gap",
        "codex_counter_discontinuity",
    }


def _floor_allows(
    floor: ProviderNativeUsage,
    point: ProviderNativeUsage,
    complements: dict[str, int] | None = None,
) -> bool:
    from ai_dev_loop.scheduler.domain.codex_attribution import (
        categories_fit_floor,
        compatible_advance,
    )

    return compatible_advance(floor, point, complements) and categories_fit_floor(
        floor, point, complements
    )


def attribute(
    current: CodexBoundary,
    previous: CodexBoundary | None,
    previous_revision: CodexRevision | None = None,
    *,
    reused_origin: bool = False,
    local_increment: ProviderNativeUsage | None = None,
    floor: ProviderNativeUsage | None = None,
    complements: dict[str, int] | None = None,
) -> CodexRevision:
    complete = current.rollout.complete if current.rollout else current.closed

    def revision(code: str | None, contribution: CodexContribution | None = None) -> CodexRevision:
        return CodexRevision(
            boundary_id=current.digest(),
            previous_boundary_id=previous.digest() if previous else None,
            coverage="unknown" if contribution is None else "complete" if complete else "partial",
            diagnostic=code,
            contribution=contribution,
        )

    value = current.value
    turn_gap = (
        current.scope == "turn"
        and value is not None
        and current.rollout is None
        and current.diagnostic in {"codex_rollout_attribution_gap", "codex_rollout_global_gap"}
    )
    if turn_gap:
        complete = False
    elif (
        current.diagnostic
        or value is None
        or not current.session_key
        or current.scope == "unverified"
    ):
        return revision(current.diagnostic or "codex_missing_boundary")
    if value is None or not current.session_key or current.scope == "unverified":
        return revision(current.diagnostic or "codex_missing_boundary")
    if previous and previous.session_key:
        if (
            previous.session_key != current.session_key
            or previous.role != current.role
            or previous.attempt_id != current.previous_attempt_id
        ):
            return revision("codex_session_mismatch")
        from ai_dev_loop.scheduler.domain.codex_attribution import scopes_conflict

        if scopes_conflict(
            previous.scope,
            previous.observations,
            current.scope,
            current.observations,
            previous_closed=previous.closed,
        ):
            return revision("codex_scope_changed")
    if current.scope == "session":
        if current.bootstrap:
            quota_retry = (
                previous is not None
                and current.previous_attempt_id == previous.attempt_id
                and previous.run_id == current.run_id
                and previous.role == current.role == "implementer"
                and previous.bootstrap
                and previous.previous_attempt_id is None
                and previous.session_key is None
                and previous.value is None
                and previous.diagnostic == "codex_no_session_quota"
            )
            if reused_origin or (current.previous_attempt_id and not quota_retry):
                return revision("codex_unverified_origin")
        if floor is not None and value is not None:
            from ai_dev_loop.scheduler.domain.codex_attribution import (
                categories_fit_floor,
                compatible_advance,
            )

            if not compatible_advance(floor, value, complements) or not categories_fit_floor(
                floor, value, complements
            ):
                return revision("codex_counter_discontinuity")
        if current.rollout:
            if (
                previous
                and previous.rollout
                and (
                    previous.rollout.turn_key == current.rollout.turn_key
                    or previous.rollout.stop > current.rollout.start
                    or current.rollout.prior is None
                    or previous.rollout.prefix.size > current.rollout.prior.size
                    or (
                        previous.rollout.prefix.size == current.rollout.prior.size
                        and previous.rollout.prefix != current.rollout.prior
                    )
                )
            ):
                return revision("codex_rollout_overlap")
            try:
                base = current.rollout.base
                if floor is not None:
                    if not _floor_allows(floor, current.rollout.end, complements):
                        return revision("codex_counter_discontinuity")
                    if not _floor_allows(floor, base, complements):
                        return revision("codex_counter_discontinuity")
                # A single measurement after a gap establishes the next
                # endpoint, without demonstrating a zero-cost interval.
                if current.rollout.closed_after_gap and (
                    base.input_tokens == value.input_tokens
                    and base.output_tokens == value.output_tokens
                ):
                    return revision("codex_boundary_gap")
                # An old session snapshot cannot close the immediately
                # preceding scheduler attempt. Keep the new endpoint for
                # successors, but charge only a measured in-task difference.
                if not current.bootstrap and not _previous_endpoint_ready(previous):
                    first = current.rollout.first_local
                    # Repeated quota notifications at one endpoint cannot
                    # prove a zero-cost retry across an unmeasured interval.
                    if first is None:
                        # A single measurement after a gap may still carry
                        # last-usage proof in its local base. A preserved
                        # cumulative endpoint without that proof stays unknown.
                        if (
                            current.diagnostic is None
                            and (current.rollout.closed_after_gap or not current.rollout.complete)
                            and (
                                base.input_tokens != value.input_tokens
                                or base.output_tokens != value.output_tokens
                            )
                        ):
                            first = base
                        else:
                            return revision("codex_boundary_gap")
                    elif (
                        first.input_tokens == value.input_tokens
                        and first.output_tokens == value.output_tokens
                    ):
                        return revision("codex_boundary_gap")
                    elif (
                        (current.rollout.closed_after_gap or not current.rollout.complete)
                        and base.input_tokens is not None
                        and first.input_tokens is not None
                        and base.input_tokens <= first.input_tokens
                        and (base.output_tokens or 0) <= (first.output_tokens or 0)
                    ):
                        # Keep a demonstrated local base that precedes the first
                        # in-task checkpoint, including last-usage proof.
                        first = base
                    base = first
                    complete = False
                if previous and previous.value:
                    delta = difference(base, previous.value)
                    if (
                        previous.closed
                        and not previous.diagnostic
                        and not (delta.input_tokens or delta.output_tokens)
                    ):
                        base = merge_snapshot(base, previous.value)
                if current.first_snapshot is not None:
                    difference(current.first_snapshot, base)
                value = difference(value, base)
                # Apply direct evidence only to the interval it describes.
                direct = current.rollout.local_increment
                if (
                    direct is not None
                    and direct.input_tokens == value.input_tokens
                    and direct.output_tokens == value.output_tokens
                ):
                    value = merge_snapshot(value, direct)
                # Recovery may independently prove the exact local delta.
                # Enrich only that contribution, never the session counters.
                if local_increment is not None:
                    value = merge_snapshot(value, local_increment)
            except ValueError:
                return revision("codex_counter_discontinuity")
        elif current.bootstrap:
            pass
        elif (
            not previous
            or not previous.session_key
            or not _previous_endpoint_ready(previous)
            or (
                previous_revision is not None
                and previous_revision.diagnostic
                in {
                    "codex_scope_changed",
                    "codex_session_mismatch",
                    "codex_unverified_origin",
                }
            )
            or (
                floor is not None
                and previous is not None
                and previous.value is not None
                and not _floor_allows(floor, previous.value, complements)
            )
        ):
            excluded = previous_revision is not None and previous_revision.diagnostic in {
                "codex_scope_changed",
                "codex_session_mismatch",
                "codex_unverified_origin",
            }
            if (
                not excluded
                and floor is not None
                and value is not None
                and _floor_allows(floor, value, complements)
                and previous is not None
                and previous.closed
                and previous.value is not None
                and _floor_allows(floor, previous.value, complements)
            ):
                base = previous.value
                if current.fallback_base is not None:
                    try:
                        base = merge_snapshot(base, current.fallback_base)
                    except ValueError:
                        return revision("codex_rollout_attribution_gap")
                try:
                    if current.first_snapshot is not None:
                        difference(current.first_snapshot, base)
                    value = difference(value, base)
                except ValueError:
                    return revision("codex_counter_discontinuity")
            else:
                return revision("codex_boundary_gap")
        else:
            if previous is None or previous.value is None:
                return revision("codex_boundary_gap")
            base = previous.value
            if floor is not None and not _floor_allows(floor, base, complements):
                return revision("codex_boundary_gap")
            if current.fallback_base is not None:
                try:
                    base = merge_snapshot(base, current.fallback_base)
                except ValueError:
                    return revision("codex_rollout_attribution_gap")
            try:
                if current.first_snapshot is not None:
                    difference(current.first_snapshot, base)
                value = difference(value, base)
            except ValueError:
                return revision("codex_counter_discontinuity")
    diagnostic = None if complete else "codex_partial_boundary"
    if turn_gap and current.diagnostic:
        diagnostic = current.diagnostic
    return revision(
        diagnostic,
        CodexContribution(
            availability="known" if complete else "partial",
            native=value,
            normalized=_normalize(value),
        ),
    )


EffectiveUsage = UsageObservationV1 | CodexContribution | PublishedUsageContribution
