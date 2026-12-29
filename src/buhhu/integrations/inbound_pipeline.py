"""Offline inbound email preparation pipeline for Indavio / Buhhu.

Composes Gmail RAW decoding, deterministic deduplication planning, and bounded MIME
parsing into candidate events and explicit rejections.
Standard library only; zero side-effects.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from .gmail_event_plan import InboundBatchPlan, InboundConflict, InboundEvent, plan_inbound_batch
from .gmail_raw_adapter import decode_gmail_raw
from .inbound_parser import InboundParseError, ParsedInboundEmail, parse_inbound_email

__all__ = [
    "PipelineInputError",
    "PreparedInbound",
    "RejectedInbound",
    "PreparedInboundBatch",
    "prepare_gmail_batch",
    "MAX_BATCH_RESPONSES",
    "ERR_BATCH_TYPE",
    "ERR_BATCH_LIMIT",
]

MAX_BATCH_RESPONSES: Final[int] = 100

ERR_BATCH_TYPE: Final[str] = "ERR_BATCH_TYPE"
ERR_BATCH_LIMIT: Final[str] = "ERR_BATCH_LIMIT"


class PipelineInputError(ValueError):
    """Raised when the root responses input violates container type or batch size bounds."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code


@dataclass(frozen=True, slots=True)
class PreparedInbound:
    event: InboundEvent
    parsed: ParsedInboundEmail


@dataclass(frozen=True, slots=True)
class RejectedInbound:
    event_key: str
    raw_sha256: str
    code: str


@dataclass(frozen=True, slots=True)
class PreparedInboundBatch:
    candidates: tuple[PreparedInbound, ...]
    rejected: tuple[RejectedInbound, ...]
    duplicate_keys: tuple[str, ...]
    conflicts: tuple[InboundConflict, ...]


def prepare_gmail_batch(
    mailbox_id: str,
    responses: list[dict],
    persisted: dict[str, str],
) -> PreparedInboundBatch:
    """Prepare a batch of Gmail RAW message responses for transactional persistence.

    Decodes RAW responses into envelopes, applies deterministic deduplication planning,
    and runs MIME parsing strictly for new non-conflicted candidate events.

    Raises:
        PipelineInputError: If responses is not an exact built-in list or exceeds 100 items.
        RawAdapterError: If any response dictionary or field violates the raw adapter contract.
        InboundPlanError: If mailbox/provider IDs, envelopes, or persisted structures violate planner rules.
    """
    if type(responses) is not list:
        raise PipelineInputError(ERR_BATCH_TYPE)
    if len(responses) > MAX_BATCH_RESPONSES:
        raise PipelineInputError(ERR_BATCH_LIMIT)

    # 1. Decode each response via standard Gmail RAW adapter.
    # Adapter errors (RawAdapterError) propagate without catch.
    envelopes: list[dict[str, Any]] = [
        decode_gmail_raw(mailbox_id, resp) for resp in responses
    ]

    # 2. Plan deduplication and detect content conflicts across batch and persisted state.
    # Planner errors (InboundPlanError) propagate without catch.
    batch_plan: InboundBatchPlan = plan_inbound_batch(envelopes, persisted)

    # 3. MIME-parse ONLY unique non-conflicted candidate events.
    # Duplicates and conflicts are never MIME parsed.
    candidates: list[PreparedInbound] = []
    rejected: list[RejectedInbound] = []

    for event in batch_plan.events:
        try:
            parsed = parse_inbound_email(event.raw_message)
            candidates.append(PreparedInbound(event=event, parsed=parsed))
        except InboundParseError as exc:
            # Catch ONLY InboundParseError; unexpected programming defects propagate.
            rejected.append(
                RejectedInbound(
                    event_key=event.event_key,
                    raw_sha256=event.raw_sha256,
                    code=exc.code,
                )
            )

    return PreparedInboundBatch(
        candidates=tuple(candidates),
        rejected=tuple(rejected),
        duplicate_keys=batch_plan.duplicate_keys,
        conflicts=batch_plan.conflicts,
    )
