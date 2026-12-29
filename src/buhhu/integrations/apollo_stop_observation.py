"""Passive Apollo contact sequence finish observation decoder.

Decodes a caller-supplied View a Contact-shaped provider payload to observe
whether a specific contact in a specific sequence has reached finished status.
The caller must establish payload provenance and freshness. This decoder does not
prove that all queued or in-flight emails have stopped.
Standard library only; zero side-effects, no HTTP/DB/OAuth/clock.
"""

from __future__ import annotations

import re
from typing import Any, Final

__all__ = [
    "ObservationInputError",
    "observe_sequence_finish",
    "STATUS_FINISHED_OBSERVED",
    "STATUS_NOT_FINISHED_OBSERVED",
    "STATUS_UNKNOWN",
    "STATUS_AMBIGUOUS",
    "OBSERVED_STATE_FINISHED",
    "OBSERVED_STATE_ACTIVE",
    "OBSERVED_STATE_PAUSED",
    "REASON_FINISHED_OBSERVED",
    "REASON_NOT_FINISHED_ACTIVE",
    "REASON_NOT_FINISHED_PAUSED",
    "REASON_NO_STATUS_RECORDS",
    "REASON_SEQUENCE_STATUS_NOT_FOUND",
    "REASON_UNRECOGNIZED_STATUS",
    "REASON_MALFORMED_PAYLOAD",
    "REASON_CONTACT_ID_MISMATCH",
    "REASON_CONTACT_EMAIL_MISMATCH",
    "REASON_AMBIGUOUS_CONFLICTING_STATES",
    "REASON_AMBIGUOUS_MULTIPLE_ENTRIES",
]

# Status codes
STATUS_FINISHED_OBSERVED: Final[str] = "finished_observed"
STATUS_NOT_FINISHED_OBSERVED: Final[str] = "not_finished_observed"
STATUS_UNKNOWN: Final[str] = "unknown"
STATUS_AMBIGUOUS: Final[str] = "ambiguous"

# Observed states
OBSERVED_STATE_FINISHED: Final[str] = "finished"
OBSERVED_STATE_ACTIVE: Final[str] = "active"
OBSERVED_STATE_PAUSED: Final[str] = "paused"

# Reason codes
REASON_FINISHED_OBSERVED: Final[str] = "sequence_finished_observed"
REASON_NOT_FINISHED_ACTIVE: Final[str] = "sequence_active_observed"
REASON_NOT_FINISHED_PAUSED: Final[str] = "sequence_paused_observed"
REASON_NO_STATUS_RECORDS: Final[str] = "no_status_records"
REASON_SEQUENCE_STATUS_NOT_FOUND: Final[str] = "sequence_status_not_found"
REASON_UNRECOGNIZED_STATUS: Final[str] = "unrecognized_sequence_status"
REASON_MALFORMED_PAYLOAD: Final[str] = "malformed_provider_payload"
REASON_CONTACT_ID_MISMATCH: Final[str] = "contact_id_mismatch"
REASON_CONTACT_EMAIL_MISMATCH: Final[str] = "contact_email_mismatch"
REASON_AMBIGUOUS_CONFLICTING_STATES: Final[str] = "ambiguous_conflicting_states"
REASON_AMBIGUOUS_MULTIPLE_ENTRIES: Final[str] = "ambiguous_multiple_distinct_entries"

# Validation patterns and limits
ID_REGEX: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{24}$")
MAX_LIST_ITEMS: Final[int] = 1000
MAX_STRING_LEN: Final[int] = 2048


class ObservationInputError(ValueError):
    """Raised when caller configuration/expected arguments violate contract."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _validate_expected_id(val: Any, err_code: str) -> str:
    if type(val) is not str or not ID_REGEX.fullmatch(val):
        raise ObservationInputError(err_code)
    return val


def _normalize_email(val: Any, err_code: str) -> str:
    if (
        type(val) is not str
        or not val.isascii()
        or not (3 <= len(val) <= 254)
        or any(ord(c) < 32 or ord(c) == 127 for c in val)
    ):
        raise ObservationInputError(err_code)

    if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9.-]+", val):
        raise ObservationInputError(err_code)

    local, sep, domain = val.partition("@")
    if not sep or not local or not domain:
        raise ObservationInputError(err_code)

    if (
        len(local) > 64
        or local.startswith(".")
        or local.endswith(".")
        or ".." in local
        or "." not in domain
        or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
            for part in domain.split(".")
        )
    ):
        raise ObservationInputError(err_code)

    return local + "@" + domain.lower()


def _is_valid_ascii_without_control(val: Any, min_len: int = 1, max_len: int = MAX_STRING_LEN) -> bool:
    if type(val) is not str or not val.isascii():
        return False
    if not (min_len <= len(val) <= max_len):
        return False
    return not any(ord(c) < 32 or ord(c) == 127 for c in val)


def observe_sequence_finish(
    contact_payload: dict,
    *,
    expected_contact_id: str,
    expected_contact_email: str,
    expected_sequence_id: str,
) -> dict:
    """Decodes a contact payload to observe sequence finish status without side-effects."""
    contact_id = _validate_expected_id(expected_contact_id, "invalid_expected_contact_id")
    sequence_id = _validate_expected_id(expected_sequence_id, "invalid_expected_sequence_id")
    expected_email = _normalize_email(expected_contact_email, "invalid_expected_contact_email")

    def _unknown(reason: str) -> dict:
        return {
            "status": STATUS_UNKNOWN,
            "reason": reason,
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "observed_state": None,
        }

    def _ambiguous(reason: str) -> dict:
        return {
            "status": STATUS_AMBIGUOUS,
            "reason": reason,
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "observed_state": None,
        }

    if type(contact_payload) is not dict:
        return _unknown(REASON_MALFORMED_PAYLOAD)

    raw_contact = contact_payload.get("contact")
    if type(raw_contact) is not dict:
        return _unknown(REASON_MALFORMED_PAYLOAD)

    payload_contact_id = raw_contact.get("id")
    if type(payload_contact_id) is not str or not ID_REGEX.fullmatch(payload_contact_id):
        return _unknown(REASON_MALFORMED_PAYLOAD)

    if payload_contact_id != contact_id:
        return _unknown(REASON_CONTACT_ID_MISMATCH)

    raw_email = raw_contact.get("email")
    if type(raw_email) is not str:
        return _unknown(REASON_MALFORMED_PAYLOAD)

    try:
        norm_payload_email = _normalize_email(raw_email, "invalid_payload_email")
    except ObservationInputError:
        return _unknown(REASON_MALFORMED_PAYLOAD)

    if norm_payload_email != expected_email:
        return _unknown(REASON_CONTACT_EMAIL_MISMATCH)

    if "emailer_campaign_ids" in raw_contact:
        campaign_ids = raw_contact["emailer_campaign_ids"]
        if type(campaign_ids) is not list or len(campaign_ids) > MAX_LIST_ITEMS:
            return _unknown(REASON_MALFORMED_PAYLOAD)

    statuses_list = raw_contact.get("contact_campaign_statuses")
    if statuses_list is None:
        return _unknown(REASON_NO_STATUS_RECORDS)

    if type(statuses_list) is not list or len(statuses_list) > MAX_LIST_ITEMS:
        return _unknown(REASON_MALFORMED_PAYLOAD)

    relevant_records: list[dict[str, Any]] = []

    for item in statuses_list:
        if type(item) is not dict:
            return _unknown(REASON_MALFORMED_PAYLOAD)

        camp_id = item.get("emailer_campaign_id")
        if type(camp_id) is str and camp_id == sequence_id:
            relevant_records.append(item)

    if not relevant_records:
        return _unknown(REASON_SEQUENCE_STATUS_NOT_FOUND)

    seen_identities: list[tuple[str, str, str]] = []
    observed_statuses: set[str] = set()

    for rec in relevant_records:
        rec_id = rec.get("id")
        if not _is_valid_ascii_without_control(rec_id, 1, MAX_STRING_LEN):
            return _unknown(REASON_SEQUENCE_STATUS_NOT_FOUND if rec_id is None else REASON_MALFORMED_PAYLOAD)

        status_val = rec.get("status")
        if status_val not in (OBSERVED_STATE_FINISHED, OBSERVED_STATE_ACTIVE, OBSERVED_STATE_PAUSED):
            return _unknown(REASON_UNRECOGNIZED_STATUS)

        observed_statuses.add(status_val)
        canon_tuple = (rec_id, sequence_id, status_val)
        if canon_tuple not in seen_identities:
            seen_identities.append(canon_tuple)

    if len(seen_identities) > 1:
        if len(observed_statuses) > 1:
            return _ambiguous(REASON_AMBIGUOUS_CONFLICTING_STATES)
        return _ambiguous(REASON_AMBIGUOUS_MULTIPLE_ENTRIES)

    _, _, final_status = seen_identities[0]

    if final_status == OBSERVED_STATE_FINISHED:
        return {
            "status": STATUS_FINISHED_OBSERVED,
            "reason": REASON_FINISHED_OBSERVED,
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "observed_state": OBSERVED_STATE_FINISHED,
        }
    elif final_status == OBSERVED_STATE_ACTIVE:
        return {
            "status": STATUS_NOT_FINISHED_OBSERVED,
            "reason": REASON_NOT_FINISHED_ACTIVE,
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "observed_state": OBSERVED_STATE_ACTIVE,
        }
    elif final_status == OBSERVED_STATE_PAUSED:
        return {
            "status": STATUS_NOT_FINISHED_OBSERVED,
            "reason": REASON_NOT_FINISHED_PAUSED,
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "observed_state": OBSERVED_STATE_PAUSED,
        }
    else:
        return _unknown(REASON_UNRECOGNIZED_STATUS)
