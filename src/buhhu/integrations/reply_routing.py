"""Passive outbound reply routing proposition module.

Evaluates an inbound email RAW against a caller-supplied outbound index to propose
routing candidates. Caller must source the index from verified provider records.
No result authenticates the sender or authorizes business state changes.
Standard library only; zero side effects, no database/HTTP/OAuth/clock.
"""

from __future__ import annotations

import re
from typing import Any, Final

from buhhu.integrations.inbound_parser import (
    InboundParseError,
    WARN_MALFORMED_ADDRESS,
    WARN_MALFORMED_ID,
    parse_inbound_email,
)

__all__ = [
    "RoutingInputError",
    "propose_reply_route",
    "STATUS_CANDIDATE",
    "STATUS_UNMATCHED",
    "STATUS_AMBIGUOUS",
    "STATUS_HELD",
    "REASON_MATCHED_THREAD",
    "REASON_MATCHED_IN_REPLY_TO",
    "REASON_MATCHED_REFERENCES",
    "REASON_MATCHED_MULTIPLE_EVIDENCE",
    "REASON_NO_EVIDENCE_MATCH",
    "REASON_AMBIGUOUS_MULTIPLE_CANDIDATES",
    "REASON_SENDER_MISMATCH",
    "REASON_MULTIPLE_FROM_ADDRESSES",
    "REASON_NO_FROM_ADDRESS",
    "REASON_AUTO_SUBMITTED",
    "REASON_DSN_DETECTED",
    "REASON_PARSE_ERROR",
    "REASON_PARSE_WARNINGS_HELD",
    "WARN_PARSE_DEFECTS",
    "WARN_UNRECOGNIZED_REFERENCES",
]

# Status codes
STATUS_CANDIDATE: Final[str] = "candidate"
STATUS_UNMATCHED: Final[str] = "unmatched"
STATUS_AMBIGUOUS: Final[str] = "ambiguous"
STATUS_HELD: Final[str] = "held"

# Reason codes
REASON_MATCHED_THREAD: Final[str] = "matched_provider_thread"
REASON_MATCHED_IN_REPLY_TO: Final[str] = "matched_in_reply_to"
REASON_MATCHED_REFERENCES: Final[str] = "matched_references"
REASON_MATCHED_MULTIPLE_EVIDENCE: Final[str] = "matched_multiple_evidence"
REASON_NO_EVIDENCE_MATCH: Final[str] = "no_evidence_match"
REASON_AMBIGUOUS_MULTIPLE_CANDIDATES: Final[str] = "ambiguous_multiple_candidates"
REASON_SENDER_MISMATCH: Final[str] = "sender_mismatch"
REASON_MULTIPLE_FROM_ADDRESSES: Final[str] = "multiple_from_addresses"
REASON_NO_FROM_ADDRESS: Final[str] = "no_from_address"
REASON_AUTO_SUBMITTED: Final[str] = "auto_submitted_detected"
REASON_DSN_DETECTED: Final[str] = "delivery_status_notification"
REASON_PARSE_ERROR: Final[str] = "inbound_parse_error"
REASON_PARSE_WARNINGS_HELD: Final[str] = "inbound_parser_defects_held"

# Warning codes
WARN_PARSE_DEFECTS: Final[str] = "inbound_parse_defects_present"
WARN_UNRECOGNIZED_REFERENCES: Final[str] = "unrecognized_references_present"

# Limits and patterns
MAX_INDEX_ITEMS: Final[int] = 1000

# Canonical UUID: strictly lowercase hexadecimal
UUID_LOWER_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# Email address constraints
DOT_ATOM_CHAR: Final[str] = r"[a-zA-Z0-9!#$%&'*+/=?^_`{|}~-]"
DOT_ATOM_LOCAL_REGEX: Final[re.Pattern[str]] = re.compile(
    rf"^{DOT_ATOM_CHAR}+(?:\.{DOT_ATOM_CHAR}+)*$"
)
DNS_LABEL_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?$"
)

# RFC Message-ID without control characters
RFC_ID_CONTENT_REGEX: Final[re.Pattern[str]] = re.compile(
    r"<[^<>\s@\x00-\x1f\x7f]+@[^<>\s@\x00-\x1f\x7f]+>"
)


class RoutingInputError(ValueError):
    """Raised when caller inputs or outbound index violate structural contracts."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _is_valid_ascii_without_control(val: str, min_len: int, max_len: int) -> bool:
    if not isinstance(val, str) or not val.isascii():
        return False
    if not (min_len <= len(val) <= max_len):
        return False
    return not any(ord(c) < 32 or ord(c) == 127 for c in val)


def _validate_recipient_email(rcpt: Any) -> None:
    if not isinstance(rcpt, str) or not rcpt.isascii():
        raise RoutingInputError("ERR_INVALID_RECIPIENT")
    if not (3 <= len(rcpt) <= 254):
        raise RoutingInputError("ERR_INVALID_RECIPIENT")
    if any(ord(c) < 32 or ord(c) == 127 for c in rcpt):
        raise RoutingInputError("ERR_INVALID_RECIPIENT")

    local, sep, domain = rcpt.rpartition("@")
    if not sep or not local or not domain:
        raise RoutingInputError("ERR_INVALID_RECIPIENT")
    if len(local) > 64:
        raise RoutingInputError("ERR_INVALID_RECIPIENT")
    if not DOT_ATOM_LOCAL_REGEX.fullmatch(local):
        raise RoutingInputError("ERR_INVALID_RECIPIENT")

    labels = domain.split(".")
    if any(not label or len(label) > 63 or not DNS_LABEL_REGEX.fullmatch(label) for label in labels):
        raise RoutingInputError("ERR_INVALID_RECIPIENT")


def _validate_index_entry(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise RoutingInputError("ERR_INVALID_INDEX_ENTRY_TYPE")

    expected_keys = {
        "mailbox_id",
        "company_id",
        "contact_id",
        "message_id",
        "message_version",
        "recipient",
        "provider_thread_id",
        "rfc_message_id",
    }
    if set(entry.keys()) != expected_keys:
        raise RoutingInputError("ERR_INVALID_INDEX_KEYS")

    mb_id = entry["mailbox_id"]
    if not _is_valid_ascii_without_control(mb_id, 1, 200):
        raise RoutingInputError("ERR_INVALID_INDEX_MAILBOX_ID")

    for id_field in ("company_id", "contact_id", "message_id"):
        id_val = entry[id_field]
        if not isinstance(id_val, str) or not UUID_LOWER_REGEX.fullmatch(id_val):
            raise RoutingInputError(f"ERR_INVALID_{id_field.upper()}")

    ver = entry["message_version"]
    if isinstance(ver, bool) or not isinstance(ver, int) or ver <= 0:
        raise RoutingInputError("ERR_INVALID_MESSAGE_VERSION")

    _validate_recipient_email(entry["recipient"])

    th_id = entry["provider_thread_id"]
    if th_id is not None and not _is_valid_ascii_without_control(th_id, 1, 200):
        raise RoutingInputError("ERR_INVALID_PROVIDER_THREAD_ID")

    rfc_id = entry["rfc_message_id"]
    if rfc_id is not None:
        if (
            not isinstance(rfc_id, str)
            or not rfc_id.isascii()
            or not (3 <= len(rfc_id) <= 1000)
            or any(ord(c) < 32 or ord(c) == 127 for c in rfc_id)
            or not RFC_ID_CONTENT_REGEX.fullmatch(rfc_id)
        ):
            raise RoutingInputError("ERR_INVALID_RFC_MESSAGE_ID")

    return entry


def _normalize_email_for_comparison(addr: str) -> tuple[str, str]:
    local, _, domain = addr.rpartition("@")
    return local, domain.lower()


def propose_reply_route(
    raw_message: bytes,
    *,
    mailbox_id: str,
    provider_thread_id: str | None,
    outbound_index: list[dict],
) -> dict:
    """Proposes routing candidates for an inbound email using RFC/thread evidence."""
    if not isinstance(raw_message, bytes):
        raise RoutingInputError("ERR_INVALID_RAW_MESSAGE_TYPE")

    if not _is_valid_ascii_without_control(mailbox_id, 1, 200):
        raise RoutingInputError("ERR_INVALID_MAILBOX_ID")

    if provider_thread_id is not None and not _is_valid_ascii_without_control(
        provider_thread_id, 1, 200
    ):
        raise RoutingInputError("ERR_INVALID_PROVIDER_THREAD_ID")

    if not isinstance(outbound_index, list):
        raise RoutingInputError("ERR_INVALID_OUTBOUND_INDEX_TYPE")

    if len(outbound_index) > MAX_INDEX_ITEMS:
        raise RoutingInputError("ERR_OUTBOUND_INDEX_TOO_LARGE")

    validated_index: list[dict[str, Any]] = []
    seen_entry_keys: dict[tuple[str, int], dict[str, Any]] = {}

    for raw_entry in outbound_index:
        entry = _validate_index_entry(raw_entry)
        msg_key = (entry["message_id"], entry["message_version"])
        if msg_key in seen_entry_keys:
            prev = seen_entry_keys[msg_key]
            if (
                prev["mailbox_id"] != entry["mailbox_id"]
                or prev["company_id"] != entry["company_id"]
                or prev["contact_id"] != entry["contact_id"]
                or prev["recipient"] != entry["recipient"]
                or prev["provider_thread_id"] != entry["provider_thread_id"]
                or prev["rfc_message_id"] != entry["rfc_message_id"]
            ):
                raise RoutingInputError("ERR_CONTRADICTORY_INDEX_ENTRIES")
        else:
            seen_entry_keys[msg_key] = entry
            validated_index.append(entry)

    try:
        parsed = parse_inbound_email(raw_message)
    except InboundParseError:
        return {
            "status": STATUS_HELD,
            "reason": REASON_PARSE_ERROR,
            "candidates": [],
            "warnings": [],
        }

    warnings: list[str] = []
    if parsed.warnings:
        warnings.append(WARN_PARSE_DEFECTS)

    # Check for critical parser defects requiring held
    critical_defects = {WARN_MALFORMED_ID, WARN_MALFORMED_ADDRESS}
    if any(w in critical_defects for w in parsed.warnings):
        return {
            "status": STATUS_HELD,
            "reason": REASON_PARSE_WARNINGS_HELD,
            "candidates": [],
            "warnings": warnings,
        }

    # Auto-Submitted check: absent or literal 'no' required
    if parsed.auto_submitted is not None:
        auto_val = parsed.auto_submitted.strip().lower()
        if not auto_val or auto_val != "no":
            return {
                "status": STATUS_HELD,
                "reason": REASON_AUTO_SUBMITTED,
                "candidates": [],
                "warnings": warnings,
            }

    # DSN check
    for addr in parsed.from_addresses:
        local, _ = _normalize_email_for_comparison(addr.address)
        if local.lower() in ("mailer-daemon", "postmaster"):
            return {
                "status": STATUS_HELD,
                "reason": REASON_DSN_DETECTED,
                "candidates": [],
                "warnings": warnings,
            }

    # Filter index by mailbox_id
    mailbox_entries = [e for e in validated_index if e["mailbox_id"] == mailbox_id]

    matched_entries: list[dict[str, Any]] = []
    matched_by_thread = False
    matched_by_in_reply_to = False
    matched_by_references = False
    unrecognized_refs = False

    for entry in mailbox_entries:
        entry_has_evidence = False

        if (
            provider_thread_id is not None
            and entry["provider_thread_id"] is not None
            and provider_thread_id == entry["provider_thread_id"]
        ):
            entry_has_evidence = True
            matched_by_thread = True

        entry_rfc_id = entry["rfc_message_id"]
        if entry_rfc_id:
            if entry_rfc_id in parsed.in_reply_to:
                entry_has_evidence = True
                matched_by_in_reply_to = True
            if entry_rfc_id in parsed.references:
                entry_has_evidence = True
                matched_by_references = True

        if entry_has_evidence:
            matched_entries.append(entry)

    known_rfc_ids = {
        e["rfc_message_id"] for e in mailbox_entries if e["rfc_message_id"]
    }
    for ref in parsed.references:
        if ref not in known_rfc_ids:
            unrecognized_refs = True
            break
    if unrecognized_refs:
        warnings.append(WARN_UNRECOGNIZED_REFERENCES)

    if not matched_entries:
        return {
            "status": STATUS_UNMATCHED,
            "reason": REASON_NO_EVIDENCE_MATCH,
            "candidates": [],
            "warnings": warnings,
        }

    # Deduplicate candidates across evidence
    candidates_dict: dict[tuple[str, int], dict[str, Any]] = {}
    for entry in matched_entries:
        key = (entry["message_id"], entry["message_version"])
        if key not in candidates_dict:
            candidates_dict[key] = {
                "company_id": entry["company_id"],
                "contact_id": entry["contact_id"],
                "message_id": entry["message_id"],
                "message_version": entry["message_version"],
            }

    sorted_candidates = sorted(
        candidates_dict.values(),
        key=lambda c: (
            c["company_id"],
            c["contact_id"],
            c["message_id"],
            c["message_version"],
        ),
    )

    # Conflicting evidence pointing to multiple outbound messages yields ambiguous
    if len(sorted_candidates) > 1:
        return {
            "status": STATUS_AMBIGUOUS,
            "reason": REASON_AMBIGUOUS_MULTIPLE_CANDIDATES,
            "candidates": sorted_candidates,
            "warnings": warnings,
        }

    # Sender validation for single candidate
    if not parsed.from_addresses:
        return {
            "status": STATUS_HELD,
            "reason": REASON_NO_FROM_ADDRESS,
            "candidates": [],
            "warnings": warnings,
        }

    if len(parsed.from_addresses) > 1:
        return {
            "status": STATUS_HELD,
            "reason": REASON_MULTIPLE_FROM_ADDRESSES,
            "candidates": [],
            "warnings": warnings,
        }

    from_addr = parsed.from_addresses[0].address
    from_norm = _normalize_email_for_comparison(from_addr)

    all_from_match = all(
        _normalize_email_for_comparison(e["recipient"]) == from_norm
        for e in matched_entries
    )

    if not all_from_match:
        return {
            "status": STATUS_HELD,
            "reason": REASON_SENDER_MISMATCH,
            "candidates": [],
            "warnings": warnings,
        }

    matched_modes = sum(
        [matched_by_thread, matched_by_in_reply_to, matched_by_references]
    )
    if matched_modes > 1:
        reason = REASON_MATCHED_MULTIPLE_EVIDENCE
    elif matched_by_thread:
        reason = REASON_MATCHED_THREAD
    elif matched_by_in_reply_to:
        reason = REASON_MATCHED_IN_REPLY_TO
    else:
        reason = REASON_MATCHED_REFERENCES

    return {
        "status": STATUS_CANDIDATE,
        "reason": reason,
        "candidates": sorted_candidates,
        "warnings": warnings,
    }
