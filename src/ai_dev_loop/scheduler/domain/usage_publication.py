"""Immutable historical usage publication. Candidate jobs are never public."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ai_dev_loop.scheduler.domain.token_usage import (
    NormalizedUsage,
    ProviderNativeUsage,
    PublishedUsageContribution,
    UsageProvider,
    normalize_codex_usage,
    normalize_cursor_usage,
)
from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256
from ai_dev_loop.scheduler.domain.usage_recalculate import (
    HISTORY_RECALCULATE_VERSION,
    RecalculateAttempt,
)

PublicationMode = Literal["apply", "resume", "revert"]
JobStatus = Literal["not_started", "running", "completed", "stopped", "conflict"]
HISTORICAL_REVISION = "historical"


class _PublicationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PublicationReceipt(_PublicationModel):
    schema_version: Literal[1] = 1
    algorithm_version: Literal["history-recalculate-v1"] = HISTORY_RECALCULATE_VERSION
    mode: PublicationMode
    scope: Literal["all"] = "all"
    job_id: str | None = None
    job_status: JobStatus
    revision_id: str | None = None
    previous_revision_id: str | None = None
    proposal_digest: str
    input_digest: str
    base_revision: str
    attempt_set_digest: str
    published: StrictBool
    diagnostics: tuple[str, ...] = ()
    original_known_total: StrictInt | None = Field(None, ge=0)
    corrected_known_total: StrictInt | None = Field(None, ge=0)
    fit_to_publish: StrictBool = False
    inventory_complete: StrictBool = False


def attempt_set_digest(attempts: tuple[RecalculateAttempt, ...] | list[RecalculateAttempt]) -> str:
    payload = [
        {
            "attempt_id": item.attempt_id,
            "run_id": item.run_id,
            "classification": item.classification,
            "corrected": item.corrected.model_dump(mode="json"),
            "original": item.original.model_dump(mode="json"),
        }
        for item in sorted(attempts, key=lambda value: (value.run_id, value.attempt_id))
    ]
    return canonical_sha256({"algorithm_version": HISTORY_RECALCULATE_VERSION, "attempts": payload})


def revision_digest(
    *,
    proposal_digest: str,
    input_digest: str,
    base_revision: str,
    attempt_set: str,
    previous_revision_id: str | None,
    membership_digest: str,
    payload_digest: str,
) -> str:
    return canonical_sha256(
        {
            "algorithm_version": HISTORY_RECALCULATE_VERSION,
            "proposal_digest": proposal_digest,
            "input_digest": input_digest,
            "base_revision": base_revision,
            "attempt_set_digest": attempt_set,
            "previous_revision_id": previous_revision_id,
            "membership_digest": membership_digest,
            "payload_digest": payload_digest,
        }
    )


def receipt_digest(
    *,
    action: Literal["publish", "revert"],
    source_revision_id: str | None,
    destination_revision_id: str | None,
    proposal_digest: str,
    job_id: str | None,
    generation: int,
) -> str:
    return canonical_sha256(
        {
            "action": action,
            "source_revision_id": source_revision_id or HISTORICAL_REVISION,
            "destination_revision_id": destination_revision_id or HISTORICAL_REVISION,
            "proposal_digest": proposal_digest,
            "job_id": job_id,
            "generation": generation,
        }
    )


def publication_coverage(classification: str) -> str | None:
    if classification == "known":
        return "complete"
    if classification in {"partial", "unknown", "not_applicable"}:
        return classification
    return None


def contribution_from_counters(
    provider: UsageProvider,
    native: ProviderNativeUsage,
    normalized: NormalizedUsage,
    *,
    classification: str,
) -> PublishedUsageContribution | None:
    if classification not in {"known", "partial"}:
        return None
    verify_published_counters(provider, native, normalized)
    return PublishedUsageContribution(
        provider=provider,
        availability="known" if classification == "known" else "partial",
        native=native,
        normalized=normalized,
    )


def contribution_from_attempt(item: RecalculateAttempt) -> PublishedUsageContribution | None:
    if item.provider not in {"cursor", "codex"}:
        return None
    if item.corrected.total_tokens is None:
        return None
    if item.corrected_native is None or item.corrected_normalized is None:
        raise ValueError("published contribution is missing provider counters")
    if item.corrected_normalized.total_tokens != item.corrected.total_tokens:
        raise ValueError("published contribution total does not match the proposal")
    return contribution_from_counters(
        item.provider,
        item.corrected_native,
        item.corrected_normalized,
        classification=item.classification,
    )


def verify_published_counters(
    provider: UsageProvider,
    native: ProviderNativeUsage,
    normalized: NormalizedUsage,
) -> None:
    if provider == "cursor":
        rebuilt_native, rebuilt = normalize_cursor_usage(native.model_dump(mode="json"))
    else:
        rebuilt_native, rebuilt = normalize_codex_usage(native.model_dump(mode="json"))
    if rebuilt_native != native or rebuilt != normalized:
        raise ValueError("published counters contradict provider normalization")
    if provider == "cursor":
        if (
            native.input_tokens is None
            or native.cache_read_tokens is None
            or native.cache_write_tokens is None
            or native.output_tokens is None
            or native.total_tokens is None
        ):
            raise ValueError("Cursor publication is missing a required native counter")
        if native.input_tokens != normalized.input_uncached:
            raise ValueError("Cursor native input is not the uncached counter")
        if (
            native.input_tokens + native.cache_read_tokens + native.cache_write_tokens
            != normalized.input_total
        ):
            raise ValueError("Cursor normalized input does not include cache categories")
        leaves: tuple[int | None, ...] = (
            normalized.input_uncached,
            normalized.cache_read,
            normalized.cache_write,
            None
            if normalized.output_total is None or normalized.reasoning_output is None
            else normalized.output_total - normalized.reasoning_output,
            normalized.reasoning_output
            if normalized.reasoning_output is not None
            else normalized.output_total,
        )
    else:
        if native.input_tokens is None or native.output_tokens is None:
            raise ValueError("Codex publication is missing a required native counter")
        if native.input_tokens != normalized.input_total:
            raise ValueError("Codex native input does not match the normalized total")
        uncached = (
            None
            if normalized.cache_read is None or normalized.input_total is None
            else normalized.input_total - normalized.cache_read
        )
        leaves = (
            uncached if normalized.cache_read is not None else normalized.input_total,
            normalized.cache_read,
            None,
            None
            if normalized.output_total is None or normalized.reasoning_output is None
            else normalized.output_total - normalized.reasoning_output,
            normalized.reasoning_output
            if normalized.reasoning_output is not None
            else normalized.output_total,
        )
    known = [value for value in leaves if value is not None]
    if any(value < 0 for value in known):
        raise ValueError("published category arithmetic is negative")
    if sum(known) != normalized.total_tokens:
        raise ValueError("published category leaves are not disjoint from the total")
    if (
        normalized.reasoning_output is not None
        and normalized.output_total is not None
        and normalized.reasoning_output > normalized.output_total
    ):
        raise ValueError("published reasoning exceeds output")
