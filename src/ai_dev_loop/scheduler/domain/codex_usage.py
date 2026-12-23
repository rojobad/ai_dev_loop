"""Immutable Codex attribution. Only authenticated boundaries enter the arithmetic."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_dev_loop.scheduler.domain.token_usage import (
    NormalizedUsage,
    ProviderNativeUsage,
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
    # A partial stream may provide a measured prefix, never a resume baseline.
    value: ProviderNativeUsage | None
    first_snapshot: ProviderNativeUsage | None = None
    closed: bool
    diagnostic: str | None = Field(default=None, pattern=r"^codex_[a-z_]+$")

    @model_validator(mode="after")
    def check(self) -> CodexBoundary:
        if self.value is not None:
            _normalize(self.value)
            if (
                self.session_key is None
                or self.source_digest is None
                or not self.envelope
                or not self.fence
                or not self.ordinal
                or not self.observations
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


def attribute(
    current: CodexBoundary,
    previous: CodexBoundary | None,
    previous_revision: CodexRevision | None = None,
    *,
    reused_origin: bool = False,
) -> CodexRevision:
    def revision(code: str | None, contribution: CodexContribution | None = None) -> CodexRevision:
        return CodexRevision(
            boundary_id=current.digest(),
            previous_boundary_id=previous.digest() if previous else None,
            coverage="unknown"
            if contribution is None
            else "complete"
            if current.closed
            else "partial",
            diagnostic=code,
            contribution=contribution,
        )

    value = current.value
    if (
        current.diagnostic
        or value is None
        or not current.session_key
        or current.scope == "unverified"
    ):
        return revision(current.diagnostic or "codex_missing_boundary")
    if previous and previous.session_key:
        if (
            previous.session_key != current.session_key
            or previous.role != current.role
            or previous.attempt_id != current.previous_attempt_id
        ):
            return revision("codex_session_mismatch")
        if previous.scope != current.scope and previous.scope != "unverified":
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
        elif (
            not previous
            or not previous.session_key
            or not previous.closed
            or not previous.value
            or previous.diagnostic
            or (
                previous_revision is not None
                and previous_revision.diagnostic
                in {
                    "codex_counter_discontinuity",
                    "codex_scope_changed",
                    "codex_session_mismatch",
                    "codex_unverified_origin",
                }
            )
        ):
            return revision("codex_boundary_gap")
        else:
            try:
                if current.first_snapshot is not None:
                    difference(current.first_snapshot, previous.value)
                value = difference(value, previous.value)
            except ValueError:
                return revision("codex_counter_discontinuity")
    return revision(
        None if current.closed else "codex_partial_boundary",
        CodexContribution(
            availability="known" if current.closed else "partial",
            native=value,
            normalized=_normalize(value),
        ),
    )


EffectiveUsage = UsageObservationV1 | CodexContribution
