"""Deterministic inbound Gmail batch deduplication planner.

Standard library only; zero side-effects.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Final

__all__ = [
    "InboundPlanError",
    "InboundEvent",
    "InboundConflict",
    "InboundBatchPlan",
    "build_event_key",
    "plan_inbound_batch",
    "MAX_BATCH_ENVELOPES",
    "MAX_TOTAL_RAW_BYTES",
    "MAX_SINGLE_RAW_BYTES",
    "MAX_ID_CHARS",
    "MAX_RFC_ID_CHARS",
    # Stable error codes
    "ERR_INVALID_ROOT_TYPE",
    "ERR_PERSISTED_INVALID",
    "ERR_BATCH_LIMIT_EXCEEDED",
    "ERR_TOTAL_BYTES_EXCEEDED",
    "ERR_ENVELOPE_TYPE_INVALID",
    "ERR_ENVELOPE_KEYS_INVALID",
    "ERR_FIELD_TYPE_INVALID",
    "ERR_ID_FORMAT_INVALID",
    "ERR_RAW_BYTES_LIMIT_EXCEEDED",
]

MAX_BATCH_ENVELOPES: Final[int] = 100
MAX_TOTAL_RAW_BYTES: Final[int] = 8 * 1024 * 1024  # 8 MiB
MAX_SINGLE_RAW_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MiB
MAX_ID_CHARS: Final[int] = 200
MAX_RFC_ID_CHARS: Final[int] = 1000

CONFLICT_REASON_MISMATCH: Final[str] = "content_mismatch"

ASCII_PRINTABLE_REGEX: Final[re.Pattern[str]] = re.compile(
    r"[\x20-\x7e]+"
)
SHA256_HEX_REGEX: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
EVENT_KEY_REGEX: Final[re.Pattern[str]] = re.compile(r"gmail-inbound:[0-9a-f]{64}")

# Safe error codes
ERR_INVALID_ROOT_TYPE: Final[str] = "ERR_INVALID_ROOT_TYPE"
ERR_PERSISTED_INVALID: Final[str] = "ERR_PERSISTED_INVALID"
ERR_BATCH_LIMIT_EXCEEDED: Final[str] = "ERR_BATCH_LIMIT_EXCEEDED"
ERR_TOTAL_BYTES_EXCEEDED: Final[str] = "ERR_TOTAL_BYTES_EXCEEDED"
ERR_ENVELOPE_TYPE_INVALID: Final[str] = "ERR_ENVELOPE_TYPE_INVALID"
ERR_ENVELOPE_KEYS_INVALID: Final[str] = "ERR_ENVELOPE_KEYS_INVALID"
ERR_FIELD_TYPE_INVALID: Final[str] = "ERR_FIELD_TYPE_INVALID"
ERR_ID_FORMAT_INVALID: Final[str] = "ERR_ID_FORMAT_INVALID"
ERR_RAW_BYTES_LIMIT_EXCEEDED: Final[str] = "ERR_RAW_BYTES_LIMIT_EXCEEDED"

EXPECTED_ENVELOPE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "mailbox_id",
        "provider_message_id",
        "thread_id",
        "rfc_message_id",
        "raw_message",
    }
)


class InboundPlanError(ValueError):
    """Raised when batch structure, types, constraints or persisted state are invalid."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class InboundEvent:
    event_key: str
    mailbox_id: str
    provider_message_id: str
    thread_id: str | None
    rfc_message_id: str | None
    raw_message: bytes
    raw_sha256: str


@dataclass(frozen=True, slots=True)
class InboundConflict:
    event_key: str
    reason: str
    observed_hashes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class InboundBatchPlan:
    events: tuple[InboundEvent, ...]
    duplicate_keys: tuple[str, ...]
    conflicts: tuple[InboundConflict, ...]


def _validate_bounded_ascii_id(val: Any) -> None:
    if not isinstance(val, str) or type(val) is not str:
        raise InboundPlanError(ERR_FIELD_TYPE_INVALID)
    if not (1 <= len(val) <= MAX_ID_CHARS):
        raise InboundPlanError(ERR_ID_FORMAT_INVALID)
    if not ASCII_PRINTABLE_REGEX.fullmatch(val) or val.startswith(' ') or val.endswith(' '):
        raise InboundPlanError(ERR_ID_FORMAT_INVALID)


def build_event_key(mailbox_id: str, provider_message_id: str) -> str:
    """Build a deterministic, separator-collision-resistant event key."""
    _validate_bounded_ascii_id(mailbox_id)
    _validate_bounded_ascii_id(provider_message_id)

    identity = json.dumps(
        ["gmail", mailbox_id, provider_message_id],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return "gmail-inbound:" + hashlib.sha256(identity).hexdigest()


def _validate_persisted(persisted: Any) -> None:
    if type(persisted) is not dict:
        raise InboundPlanError(ERR_PERSISTED_INVALID)

    for k, v in persisted.items():
        if type(k) is not str or type(v) is not str:
            raise InboundPlanError(ERR_PERSISTED_INVALID)
        if not EVENT_KEY_REGEX.fullmatch(k):
            raise InboundPlanError(ERR_PERSISTED_INVALID)
        if not SHA256_HEX_REGEX.fullmatch(v):
            raise InboundPlanError(ERR_PERSISTED_INVALID)


def plan_inbound_batch(
    envelopes: list[dict], persisted: dict[str, str]
) -> InboundBatchPlan:
    """Plan deduplicated candidate inbound events and conflicts from a raw batch."""
    if type(envelopes) is not list:
        raise InboundPlanError(ERR_INVALID_ROOT_TYPE)

    _validate_persisted(persisted)

    if len(envelopes) > MAX_BATCH_ENVELOPES:
        raise InboundPlanError(ERR_BATCH_LIMIT_EXCEEDED)

    # Preflight check: validate types and raw bytes sum before hashing
    total_raw_bytes = 0
    for env in envelopes:
        if type(env) is not dict:
            raise InboundPlanError(ERR_ENVELOPE_TYPE_INVALID)
        if any(type(key) is not str for key in env) or set(env) != EXPECTED_ENVELOPE_KEYS:
            raise InboundPlanError(ERR_ENVELOPE_KEYS_INVALID)

        raw_msg = env["raw_message"]
        # Must be immutable bytes, not bytearray or other types
        if type(raw_msg) is not bytes:
            raise InboundPlanError(ERR_FIELD_TYPE_INVALID)
        if len(raw_msg) > MAX_SINGLE_RAW_BYTES:
            raise InboundPlanError(ERR_RAW_BYTES_LIMIT_EXCEEDED)
        total_raw_bytes += len(raw_msg)

    if total_raw_bytes > MAX_TOTAL_RAW_BYTES:
        raise InboundPlanError(ERR_TOTAL_BYTES_EXCEEDED)

    # Key order tracking
    first_seen_key_order: list[str] = []
    # key -> list of envelope dicts in appearance order
    batch_records_by_key: dict[str, list[dict]] = {}

    for env in envelopes:
        mailbox_id = env["mailbox_id"]
        provider_message_id = env["provider_message_id"]
        _validate_bounded_ascii_id(mailbox_id)
        _validate_bounded_ascii_id(provider_message_id)

        thread_id = env["thread_id"]
        if thread_id is not None:
            _validate_bounded_ascii_id(thread_id)

        rfc_id = env["rfc_message_id"]
        if rfc_id is not None:
            if type(rfc_id) is not str or len(rfc_id) > MAX_RFC_ID_CHARS:
                raise InboundPlanError(ERR_FIELD_TYPE_INVALID)

        key = build_event_key(mailbox_id, provider_message_id)

        if key not in batch_records_by_key:
            first_seen_key_order.append(key)
            batch_records_by_key[key] = []
        batch_records_by_key[key].append(env)

    # Classify keys after full batch inspection
    conflict_keys: set[str] = set()
    conflicts_dict: dict[str, InboundConflict] = {}

    for key in first_seen_key_order:
        env_list = batch_records_by_key[key]
        persisted_hash = persisted.get(key)

        observed_hashes: list[str] = []
        if persisted_hash is not None:
            observed_hashes.append(persisted_hash)

        for env in env_list:
            h = hashlib.sha256(env["raw_message"]).hexdigest()
            if h not in observed_hashes:
                observed_hashes.append(h)

        if len(observed_hashes) > 1:
            conflict_keys.add(key)
            conflicts_dict[key] = InboundConflict(
                event_key=key,
                reason=CONFLICT_REASON_MISMATCH,
                observed_hashes=tuple(observed_hashes),
            )

    events: list[InboundEvent] = []
    duplicate_keys: list[str] = []
    conflicts: list[InboundConflict] = []

    # Populate in strict input appearance order
    # Process conflicts first in first-seen key order
    for key in first_seen_key_order:
        if key in conflict_keys:
            conflicts.append(conflicts_dict[key])

    # Process events and duplicates preserving batch occurrence order
    for env in envelopes:
        mailbox_id = env["mailbox_id"]
        provider_message_id = env["provider_message_id"]
        key = build_event_key(mailbox_id, provider_message_id)

        # Rule 3: Conflicted keys contribute no entries to duplicate_keys or events
        if key in conflict_keys:
            continue

        persisted_hash = persisted.get(key)
        raw_msg = env["raw_message"]
        current_hash = hashlib.sha256(raw_msg).hexdigest()

        if persisted_hash is not None:
            # Rule 2: Previously persisted same key/hash emits no event; each is a duplicate
            duplicate_keys.append(key)
        else:
            # Not in persisted: check if already emitted an event for this key in this batch
            already_emitted = any(ev.event_key == key for ev in events)
            if not already_emitted:
                # Rule 1: Emit exactly one event preserving first envelope's metadata
                events.append(
                    InboundEvent(
                        event_key=key,
                        mailbox_id=mailbox_id,
                        provider_message_id=provider_message_id,
                        thread_id=env["thread_id"],
                        rfc_message_id=env["rfc_message_id"],
                        raw_message=raw_msg,
                        raw_sha256=current_hash,
                    )
                )
            else:
                # Rule 2: Repeated occurrence in batch contributes its key to duplicate_keys
                duplicate_keys.append(key)

    return InboundBatchPlan(
        events=tuple(events),
        duplicate_keys=tuple(duplicate_keys),
        conflicts=tuple(conflicts),
    )
