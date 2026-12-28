"""Deterministic historical usage preview. No I/O and no publication."""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ai_dev_loop.scheduler.domain.codex_usage import difference
from ai_dev_loop.scheduler.domain.token_usage import (
    NormalizedUsage,
    ProviderNativeUsage,
    normalize_codex_usage,
    normalize_cursor_usage,
)
from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256

HISTORY_RECALCULATE_VERSION: Literal["history-recalculate-v1"] = "history-recalculate-v1"
CODEX_ROLLOUT_RECALCULATE_VERSION: Literal["history-recalculate-codex-rollouts-v1"] = (
    "history-recalculate-codex-rollouts-v1"
)
RecalculateAlgorithm = Literal["history-recalculate-v1", "history-recalculate-codex-rollouts-v1"]
CURSOR_CLI_CACHE_SEMANTICS_PROVEN = False
_CLI_COUNTERS = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
_SESSION_ID_MARKERS = ("session_id", "thread_id", "reviewer_session_id")
_PUBLIC_CODE = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
_ALLOWED_ROLLOUT_ERRORS = frozenset(
    {
        "codex_rollout_budget",
        "codex_rollout_unverified",
        "codex_rollout_global_gap",
        "codex_rollout_attribution_gap",
        "codex_rollout_conflict",
        "codex_rollout_missing",
        "codex_rollout_unsafe",
        "codex_rollout_corrupt",
        "codex_rollout_ambiguous",
        "codex_rollout_recovered",
    }
)

AttemptClass = Literal[
    "active",
    "non_inference",
    "not_applicable",
    "unknown",
    "partial",
    "known",
    "debt",
    "conflict",
    "unverified_candidate",
]
Fitness = Literal["ready", "incomplete", "conflict", "blocked"]


class _PreviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class UsageAmount(_PreviewModel):
    total_tokens: StrictInt | None = Field(None, ge=0)
    input_tokens: StrictInt | None = Field(None, ge=0)
    output_tokens: StrictInt | None = Field(None, ge=0)
    cache_read: StrictInt | None = Field(None, ge=0)
    cache_write: StrictInt | None = Field(None, ge=0)


class RecalculateAttempt(_PreviewModel):
    run_id: str
    attempt_id: str
    project_name: str | None = None
    sequence_id: str | None = None
    lineage_root: str | None = None
    provider: Literal["cursor", "codex"] | None = None
    role: Literal["implementer", "reviewer"] | None = None
    stage: Literal["initial", "correction", "review"] | None = None
    configured_model: str | None = None
    classification: AttemptClass
    original: UsageAmount
    observed_cumulative: UsageAmount
    corrected: UsageAmount
    excluded: UsageAmount
    proven: UsageAmount | None = Field(None, exclude_if=lambda value: value is None)
    recovered: UsageAmount | None = Field(None, exclude_if=lambda value: value is None)
    exclusion_causes: tuple[str, ...] = ()
    missing_evidence: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()
    source_digests: tuple[str, ...] = ()
    prefix_digests: tuple[str, ...] = ()
    publisher_attempt_id: str | None = None
    effect_kind: str | None = None
    correctable: StrictBool = False
    corrected_native: ProviderNativeUsage | None = Field(None, exclude=True)
    corrected_normalized: NormalizedUsage | None = Field(None, exclude=True)
    session_key: str | None = Field(None, exclude=True)
    previous_attempt_id: str | None = Field(None, exclude=True)
    inference: StrictBool = Field(False, exclude=True)


class RecalculateSummary(_PreviewModel):
    projects: StrictInt = Field(ge=0)
    runs: StrictInt = Field(ge=0)
    sequences: StrictInt = Field(ge=0)
    lineages: StrictInt = Field(ge=0)
    attempts: StrictInt = Field(ge=0)
    publishers: StrictInt = Field(ge=0)
    idle_runs: StrictInt = Field(ge=0)
    active: StrictInt = Field(ge=0)
    non_inference: StrictInt = Field(ge=0)
    not_applicable: StrictInt = Field(ge=0)
    unknown: StrictInt = Field(ge=0)
    partial: StrictInt = Field(ge=0)
    known: StrictInt = Field(ge=0)
    debt: StrictInt = Field(ge=0)
    conflict: StrictInt = Field(ge=0)
    unverified_candidate: StrictInt = Field(ge=0)
    original_known_total: StrictInt | None = Field(None, ge=0)
    corrected_known_total: StrictInt | None = Field(None, ge=0)
    excluded_total: StrictInt | None = Field(None, ge=0)
    pending: StrictInt = Field(ge=0)
    corrected_by_role: tuple[tuple[str, int], ...] = ()
    corrected_by_model: tuple[tuple[str, int], ...] = ()
    corrected_by_lineage: tuple[tuple[str, int], ...] = ()


class RecalculateReceipt(_PreviewModel):
    schema_version: Literal[1] = 1
    algorithm_version: RecalculateAlgorithm = HISTORY_RECALCULATE_VERSION
    mode: Literal["check"] = "check"
    scope: Literal["all"] = "all"
    base_schema_version: StrictInt = Field(ge=0)
    base_revision: str
    input_digest: str
    proposal_digest: str
    inventory_complete: StrictBool
    fit_to_publish: StrictBool
    fitness: Fitness
    summary: RecalculateSummary
    diagnostics: tuple[str, ...] = ()
    exclusions: tuple[str, ...] = ()
    attempts: tuple[RecalculateAttempt, ...] = ()
    idle_run_ids: tuple[str, ...] = ()
    publisher_keys: tuple[str, ...] = ()
    page_offset: StrictInt = Field(ge=0)
    page_size: StrictInt = Field(ge=1)
    page_count: StrictInt = Field(ge=0)


def empty_amount() -> UsageAmount:
    return UsageAmount(
        total_tokens=None,
        input_tokens=None,
        output_tokens=None,
        cache_read=None,
        cache_write=None,
    )


def amount_from_normalized(value: NormalizedUsage | None) -> UsageAmount:
    if value is None:
        return empty_amount()
    return UsageAmount(
        total_tokens=value.total_tokens,
        input_tokens=value.input_total,
        output_tokens=value.output_total,
        cache_read=value.cache_read,
        cache_write=value.cache_write,
    )


def amount_from_native_codex(native: ProviderNativeUsage | None) -> UsageAmount:
    if native is None:
        return empty_amount()
    _, normalized = normalize_codex_usage(native.model_dump())
    return amount_from_normalized(normalized)


def add_known(left: int | None, right: int | None) -> int | None:
    if right is None:
        return left
    if left is None:
        return right
    return left + right


class CodexJsonlInspection:
    """Authenticated historical Codex JSONL counters and declared identity/scope."""

    __slots__ = (
        "parsed",
        "ordinal",
        "identity_ok",
        "scopes",
        "mixed_scopes",
        "truncated_tail",
        "started",
        "turn_id",
        "turn_conflict",
    )

    def __init__(
        self,
        parsed: list[tuple[int, ProviderNativeUsage, NormalizedUsage]],
        ordinal: int,
        *,
        identity_ok: bool,
        scopes: frozenset[str],
        truncated_tail: bool,
        started: int,
        turn_id: str | None = None,
        turn_conflict: bool = False,
    ) -> None:
        self.parsed = parsed
        self.ordinal = ordinal
        self.identity_ok = identity_ok
        self.scopes = scopes
        self.mixed_scopes = len(scopes) > 1
        self.truncated_tail = truncated_tail
        self.started = started
        self.turn_id = turn_id
        self.turn_conflict = turn_conflict


def inspect_codex_jsonl(text: str, session_id: str | None = None) -> CodexJsonlInspection:
    """Parse historical Codex exec JSONL, including thread identity and declared scope."""

    parsed: list[tuple[int, ProviderNativeUsage, NormalizedUsage]] = []
    ordinal = 0
    started = 0
    turn_id = None
    turn_conflict = False
    scopes: set[str] = set()
    identity_ok = True
    truncated_tail = False

    def _bind_turn(raw_turn: object) -> None:
        nonlocal turn_id, turn_conflict
        if not isinstance(raw_turn, str) or not raw_turn:
            return
        if turn_id is None:
            if not turn_conflict:
                turn_id = raw_turn
            return
        if turn_id != raw_turn:
            turn_conflict = True
            turn_id = None

    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            truncated_tail = True
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "thread.started" or "thread_id" in event:
            thread = event.get("thread_id")
            if session_id:
                identity_ok &= thread == session_id
            elif isinstance(thread, str) and thread:
                identity_ok &= True
        event_type = event.get("type")
        if event_type == "turn.started":
            started += 1
            if started > 1:
                turn_conflict = True
                turn_id = None
            _bind_turn(event.get("turn_id"))
        if event_type in {"turn.completed", "turn.failed"}:
            _bind_turn(event.get("turn_id"))
        if event_type != "turn.completed":
            continue
        scope = event.get("usage_scope", "session")
        scopes.add(scope if scope in ("session", "turn") else "unverified")
        ordinal += 1
        if event.get("usage") is None:
            continue
        try:
            native, normalized = normalize_codex_usage(event["usage"])
        except Exception:
            continue
        parsed.append((ordinal, native, normalized))
    if turn_conflict:
        turn_id = None
    return CodexJsonlInspection(
        parsed,
        ordinal,
        identity_ok=identity_ok,
        scopes=frozenset(scopes),
        truncated_tail=truncated_tail,
        started=started,
        turn_id=turn_id,
        turn_conflict=turn_conflict,
    )


def parse_codex_jsonl(
    text: str,
) -> tuple[list[tuple[int, ProviderNativeUsage, NormalizedUsage]], int]:
    """Parse historical Codex exec JSONL. Does not invent a digest."""

    inspected = inspect_codex_jsonl(text)
    return inspected.parsed, inspected.ordinal


def parse_cursor_cli_jsonl(text: str) -> dict[str, int] | None:
    """Detect a historical Cursor CLI result record inside JSONL. Never derives a total."""

    decoder = json.JSONDecoder()
    found: dict[str, int] | None = None
    index = 0
    length = len(text)
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        try:
            event, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            break
        counters = detect_cursor_cli_usage(event)
        if counters is not None:
            found = counters
        index = end
    return found


def public_code(value: object) -> str | None:
    if not isinstance(value, str) or not _PUBLIC_CODE.fullmatch(value):
        return None
    return value


def public_rollout_error(value: object) -> str | None:
    if isinstance(value, str) and value in _ALLOWED_ROLLOUT_ERRORS:
        return value
    return None


def detect_cursor_cli_usage(raw: object) -> dict[str, int] | None:
    """Detect historical Cursor CLI camelCase counters. Never derives a total."""

    payload = raw
    if isinstance(raw, dict) and isinstance(raw.get("usage"), dict):
        payload = raw["usage"]
    if not isinstance(payload, dict):
        return None
    if any(field not in payload for field in _CLI_COUNTERS):
        return None
    if "total_tokens" in payload or "totalTokens" in payload:
        return None
    counters: dict[str, int] = {}
    for field in _CLI_COUNTERS:
        value = payload[field]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        counters[field] = value
    return counters


def cursor_cli_total_if_proven(counters: dict[str, int]) -> int | None:
    """Historical CLI cache semantics are unproven; do not copy the SDK formula."""

    del counters
    if not CURSOR_CLI_CACHE_SEMANTICS_PROVEN:
        return None
    return None


def detect_cursor_sdk_usage(raw: object) -> tuple[ProviderNativeUsage, NormalizedUsage] | None:
    payload = raw
    if isinstance(raw, dict) and isinstance(raw.get("usage"), dict):
        payload = raw["usage"]
    try:
        return normalize_cursor_usage(payload, recorded=True)
    except Exception:
        return None


def session_delta(
    current: ProviderNativeUsage, previous: ProviderNativeUsage | None
) -> ProviderNativeUsage:
    if previous is None:
        return current
    return difference(current, previous)


def authorized_digest(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 64:
        return None
    if any(char not in "0123456789abcdef" for char in value):
        return None
    return value


def relative_source_path(value: object) -> str | None:
    if not isinstance(value, str) or not value or value.startswith(("/", "\\")) or "\\" in value:
        return None
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return value


def redact_preview_text(text: str) -> str:
    lowered = text.lower()
    if any(marker in lowered for marker in _SESSION_ID_MARKERS):
        return "redacted"
    if "/home/" in text or "/mnt/" in text or "codex_home" in lowered or "\n" in text:
        return "redacted"
    if public_code(text) is None:
        return "redacted"
    return text


def fingerprint(payload: object) -> str:
    return canonical_sha256(payload)


def input_fingerprint(payload: object, algorithm_version: str = HISTORY_RECALCULATE_VERSION) -> str:
    return fingerprint({"algorithm_version": algorithm_version, "input": payload})


def proposal_fingerprint(
    payload: object, algorithm_version: str = HISTORY_RECALCULATE_VERSION
) -> str:
    return fingerprint({"algorithm_version": algorithm_version, "proposal": payload})
