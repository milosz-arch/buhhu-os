"""Pure planner for retrying authorized read operations in Indavio integrations.

Standard library only; zero side-effects.
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime
from email.utils import parsedate_to_datetime
import math
import re
from typing import Final, Literal

__all__ = [
    "RetryInputError",
    "ReadRetryPlan",
    "plan_read_retry",
    "PERMITTED_READ_OPERATIONS",
    "RETRYABLE_STATUS_CODES",
    "MAX_ATTEMPTS",
    "MAX_INLINE_DELAY_SECONDS",
    "MAX_BUDGET_SECONDS",
    "MAX_RETRY_AFTER_HEADER_CHARS",
    "MAX_RETRY_AFTER_SECONDS",
    # Input error codes
    "ERR_INVALID_OPERATION",
    "ERR_INVALID_ATTEMPT",
    "ERR_INVALID_STATUS_CODE",
    "ERR_INVALID_TRANSPORT_ERROR",
    "ERR_CONTRADICTORY_ERROR_STATE",
    "ERR_INVALID_RETRY_AFTER",
    "ERR_INVALID_NOW_TIMESTAMP",
    "ERR_INVALID_ELAPSED_SECONDS",
    # Plan reason codes
    "REASON_OPERATION_NOT_RETRYABLE",
    "REASON_STATUS_NOT_RETRYABLE",
    "REASON_MAX_ATTEMPTS_EXCEEDED",
    "REASON_RETRY_DEFAULT_BACKOFF",
    "REASON_RETRY_AFTER_SECONDS",
    "REASON_RETRY_AFTER_DATE",
    "REASON_RETRY_AFTER_FALLBACK",
    "REASON_DEFERRED_EXCEEDS_INLINE_LIMIT",
    "REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET",
]

PERMITTED_READ_OPERATIONS: Final[frozenset[str]] = frozenset(
    {
        "apollo_profile_read",
        "apollo_mailboxes_read",
        "apollo_schedules_read",
        "apollo_credit_read",
        "attio_metadata_read",
        "attio_record_read",
        "gmail_message_read",
        "gmail_history_read",
    }
)

RETRYABLE_STATUS_CODES: Final[frozenset[int]] = frozenset({429, 500, 502, 503, 504})

MAX_ATTEMPTS: Final[int] = 3
MAX_INLINE_DELAY_SECONDS: Final[float] = 10.0
MAX_BUDGET_SECONDS: Final[float] = 30.0
MAX_RETRY_AFTER_HEADER_CHARS: Final[int] = 200
MAX_RETRY_AFTER_SECONDS: Final[int] = 86400

ASCII_DIGITS_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[0-9]+$")
CONTROL_CHARS_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")

# Stable error codes
ERR_INVALID_OPERATION: Final[str] = "ERR_INVALID_OPERATION"
ERR_INVALID_ATTEMPT: Final[str] = "ERR_INVALID_ATTEMPT"
ERR_INVALID_STATUS_CODE: Final[str] = "ERR_INVALID_STATUS_CODE"
ERR_INVALID_TRANSPORT_ERROR: Final[str] = "ERR_INVALID_TRANSPORT_ERROR"
ERR_CONTRADICTORY_ERROR_STATE: Final[str] = "ERR_CONTRADICTORY_ERROR_STATE"
ERR_INVALID_RETRY_AFTER: Final[str] = "ERR_INVALID_RETRY_AFTER"
ERR_INVALID_NOW_TIMESTAMP: Final[str] = "ERR_INVALID_NOW_TIMESTAMP"
ERR_INVALID_ELAPSED_SECONDS: Final[str] = "ERR_INVALID_ELAPSED_SECONDS"

# Stable reason codes
REASON_OPERATION_NOT_RETRYABLE: Final[str] = "REASON_OPERATION_NOT_RETRYABLE"
REASON_STATUS_NOT_RETRYABLE: Final[str] = "REASON_STATUS_NOT_RETRYABLE"
REASON_MAX_ATTEMPTS_EXCEEDED: Final[str] = "REASON_MAX_ATTEMPTS_EXCEEDED"
REASON_RETRY_DEFAULT_BACKOFF: Final[str] = "REASON_RETRY_DEFAULT_BACKOFF"
REASON_RETRY_AFTER_SECONDS: Final[str] = "REASON_RETRY_AFTER_SECONDS"
REASON_RETRY_AFTER_DATE: Final[str] = "REASON_RETRY_AFTER_DATE"
REASON_RETRY_AFTER_FALLBACK: Final[str] = "REASON_RETRY_AFTER_FALLBACK"
REASON_DEFERRED_EXCEEDS_INLINE_LIMIT: Final[str] = "REASON_DEFERRED_EXCEEDS_INLINE_LIMIT"
REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET: Final[str] = "REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET"


class RetryInputError(ValueError):
    """Raised when plan_read_retry is called with invalid argument types or values."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ReadRetryPlan:
    decision: Literal["retry", "defer", "stop"]
    delay_seconds: float | None
    next_attempt: int | None
    reason: str


def _parse_retry_after(
    raw_header: str, now: datetime.datetime
) -> tuple[float | None, str]:
    """Parse Retry-After header string, returning (delay_seconds, source_reason)."""
    if len(raw_header) > MAX_RETRY_AFTER_HEADER_CHARS or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in raw_header):
        return None, REASON_RETRY_AFTER_FALLBACK
    trimmed = raw_header.strip(' ')
    if not trimmed:
        return None, REASON_RETRY_AFTER_FALLBACK

    # 1. Unsigned ASCII integer seconds
    if ASCII_DIGITS_PATTERN.fullmatch(trimmed):
        # Bound length before int conversion to avoid DOS
        significant = trimmed.lstrip('0') or '0'
        if len(significant) > 5:
            return None, REASON_RETRY_AFTER_FALLBACK
        try:
            val = int(significant)
            if 0 <= val <= MAX_RETRY_AFTER_SECONDS:
                return float(val), REASON_RETRY_AFTER_SECONDS
            return None, REASON_RETRY_AFTER_FALLBACK
        except Exception:
            return None, REASON_RETRY_AFTER_FALLBACK

    # 2. HTTP-date format
    try:
        dt = parsedate_to_datetime(trimmed)
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None, REASON_RETRY_AFTER_FALLBACK
        delta = (dt - now).total_seconds()
        clamped_seconds = max(0.0, delta)
        ceil_delay = float(math.ceil(clamped_seconds))
        return ceil_delay, REASON_RETRY_AFTER_DATE
    except Exception:
        return None, REASON_RETRY_AFTER_FALLBACK


def plan_read_retry(
    *,
    operation: str,
    attempt: int,
    status_code: int | None,
    retry_after: str | None,
    now: datetime.datetime,
    elapsed_seconds: float = 0.0,
    transport_error: bool = False,
) -> ReadRetryPlan:
    """Calculate the retry plan for a failed read integration attempt."""
    # 1. Validate argument types and values
    if not isinstance(operation, str) or not operation.strip():
        raise RetryInputError(ERR_INVALID_OPERATION)

    # Reject boolean as attempt
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
        raise RetryInputError(ERR_INVALID_ATTEMPT)

    # Reject boolean as transport_error
    if not isinstance(transport_error, bool):
        raise RetryInputError(ERR_INVALID_TRANSPORT_ERROR)

    # Reject boolean as status_code
    if isinstance(status_code, bool):
        raise RetryInputError(ERR_INVALID_STATUS_CODE)

    if status_code is not None:
        if not isinstance(status_code, int) or status_code < 100 or status_code > 599:
            raise RetryInputError(ERR_INVALID_STATUS_CODE)

    if transport_error:
        if status_code is not None:
            raise RetryInputError(ERR_CONTRADICTORY_ERROR_STATE)
    else:
        if status_code is None:
            raise RetryInputError(ERR_CONTRADICTORY_ERROR_STATE)

    if retry_after is not None and not isinstance(retry_after, str):
        raise RetryInputError(ERR_INVALID_RETRY_AFTER)

    if not isinstance(now, datetime.datetime):
        raise RetryInputError(ERR_INVALID_NOW_TIMESTAMP)
    try:
        aware = now.tzinfo is not None and now.utcoffset() is not None
    except (ValueError, TypeError, OverflowError):
        raise RetryInputError(ERR_INVALID_NOW_TIMESTAMP) from None
    if not aware:
        raise RetryInputError(ERR_INVALID_NOW_TIMESTAMP)

    if (
        isinstance(elapsed_seconds, bool)
        or not isinstance(elapsed_seconds, (int, float))
    ):
        raise RetryInputError(ERR_INVALID_ELAPSED_SECONDS)

    try:
        elapsed_float = float(elapsed_seconds)
    except (ValueError, TypeError, OverflowError):
        raise RetryInputError(ERR_INVALID_ELAPSED_SECONDS) from None
    if not math.isfinite(elapsed_float) or elapsed_float < 0:
        raise RetryInputError(ERR_INVALID_ELAPSED_SECONDS)

    # 2. Check operation authorization
    if operation not in PERMITTED_READ_OPERATIONS:
        return ReadRetryPlan(
            decision="stop",
            delay_seconds=None,
            next_attempt=None,
            reason=REASON_OPERATION_NOT_RETRYABLE,
        )

    # 3. Check attempt budget
    if attempt >= MAX_ATTEMPTS:
        return ReadRetryPlan(
            decision="stop",
            delay_seconds=None,
            next_attempt=None,
            reason=REASON_MAX_ATTEMPTS_EXCEEDED,
        )

    # 4. Check failure retryability
    if not transport_error:
        assert status_code is not None
        if status_code not in RETRYABLE_STATUS_CODES:
            return ReadRetryPlan(
                decision="stop",
                delay_seconds=None,
                next_attempt=None,
                reason=REASON_STATUS_NOT_RETRYABLE,
            )

    # 5. Determine base backoff
    default_backoff = 1.0 if attempt == 1 else 2.0
    computed_delay = default_backoff
    plan_reason = REASON_RETRY_DEFAULT_BACKOFF

    # 6. Evaluate Retry-After if provided for retryable HTTP statuses
    if not transport_error and retry_after is not None:
        advised_delay, reason_code = _parse_retry_after(retry_after, now)
        if advised_delay is not None:
            computed_delay = max(default_backoff, advised_delay)
            plan_reason = reason_code
        else:
            computed_delay = default_backoff
            plan_reason = REASON_RETRY_AFTER_FALLBACK

    # 7. Evaluate inline delay and budget limits
    if computed_delay > MAX_INLINE_DELAY_SECONDS:
        return ReadRetryPlan(
            decision="defer",
            delay_seconds=computed_delay,
            next_attempt=None,
            reason=REASON_DEFERRED_EXCEEDS_INLINE_LIMIT,
        )

    if (elapsed_float + computed_delay) > MAX_BUDGET_SECONDS:
        return ReadRetryPlan(
            decision="defer",
            delay_seconds=computed_delay,
            next_attempt=None,
            reason=REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET,
        )

    # 8. Retry
    return ReadRetryPlan(
        decision="retry",
        delay_seconds=computed_delay,
        next_attempt=attempt + 1,
        reason=plan_reason,
    )
