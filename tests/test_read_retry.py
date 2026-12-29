"""Tests for pure read retry planner."""

import datetime
import math
import pytest

from buhhu.integrations.read_retry import (
    PERMITTED_READ_OPERATIONS,
    ReadRetryPlan,
    RetryInputError,
    plan_read_retry,
    ERR_INVALID_OPERATION,
    ERR_INVALID_ATTEMPT,
    ERR_INVALID_STATUS_CODE,
    ERR_INVALID_TRANSPORT_ERROR,
    ERR_CONTRADICTORY_ERROR_STATE,
    ERR_INVALID_RETRY_AFTER,
    ERR_INVALID_NOW_TIMESTAMP,
    ERR_INVALID_ELAPSED_SECONDS,
    REASON_OPERATION_NOT_RETRYABLE,
    REASON_STATUS_NOT_RETRYABLE,
    REASON_MAX_ATTEMPTS_EXCEEDED,
    REASON_RETRY_DEFAULT_BACKOFF,
    REASON_RETRY_AFTER_SECONDS,
    REASON_RETRY_AFTER_DATE,
    REASON_RETRY_AFTER_FALLBACK,
    REASON_DEFERRED_EXCEEDS_INLINE_LIMIT,
    REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET,
)

UTC = datetime.timezone.utc
BASE_TIME = datetime.datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC)


def test_all_permitted_read_operations_allowed():
    for op in PERMITTED_READ_OPERATIONS:
        plan = plan_read_retry(
            operation=op,
            attempt=1,
            status_code=500,
            retry_after=None,
            now=BASE_TIME,
        )
        assert plan.decision == "retry"
        assert plan.next_attempt == 2
        assert plan.delay_seconds == 1.0
        assert plan.reason == REASON_RETRY_DEFAULT_BACKOFF


def test_writes_and_unknown_operations_denied():
    prohibited_ops = [
        "apollo_send",
        "apollo_enroll",
        "apollo_mailbox_create",
        "attio_record_create",
        "attio_record_update",
        "attio_approve",
        "gmail_message_send",
        "gmail_label_update",
        "unknown_read_op",
        "random_operation",
    ]
    for op in prohibited_ops:
        plan = plan_read_retry(
            operation=op,
            attempt=1,
            status_code=429,
            retry_after=None,
            now=BASE_TIME,
        )
        assert plan.decision == "stop"
        assert plan.delay_seconds is None
        assert plan.next_attempt is None
        assert plan.reason == REASON_OPERATION_NOT_RETRYABLE


def test_failed_send_with_429_or_timeout_always_stops():
    # Explicit check: failed send cannot retry or defer under any failure
    for code, transport in [(429, False), (None, True), (504, False)]:
        plan = plan_read_retry(
            operation="apollo_send",
            attempt=1,
            status_code=code,
            retry_after="5",
            now=BASE_TIME,
            transport_error=transport,
        )
        assert plan.decision == "stop"
        assert plan.delay_seconds is None
        assert plan.next_attempt is None
        assert plan.reason == REASON_OPERATION_NOT_RETRYABLE


def test_non_retryable_statuses_and_success_denied():
    for code in [200, 201, 204, 301, 400, 401, 403, 404, 409, 422]:
        plan = plan_read_retry(
            operation="apollo_profile_read",
            attempt=1,
            status_code=code,
            retry_after=None,
            now=BASE_TIME,
        )
        assert plan.decision == "stop"
        assert plan.delay_seconds is None
        assert plan.next_attempt is None
        assert plan.reason == REASON_STATUS_NOT_RETRYABLE


def test_transport_error_success_and_contradictions():
    # Valid transport error with status_code=None
    plan = plan_read_retry(
        operation="gmail_message_read",
        attempt=1,
        status_code=None,
        retry_after=None,
        now=BASE_TIME,
        transport_error=True,
    )
    assert plan.decision == "retry"
    assert plan.next_attempt == 2
    assert plan.delay_seconds == 1.0

    # Contradiction: transport_error=True with status_code
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="gmail_message_read",
            attempt=1,
            status_code=500,
            retry_after=None,
            now=BASE_TIME,
            transport_error=True,
        )
    assert exc.value.code == ERR_CONTRADICTORY_ERROR_STATE

    # Contradiction: transport_error=False with status_code=None
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="gmail_message_read",
            attempt=1,
            status_code=None,
            retry_after=None,
            now=BASE_TIME,
            transport_error=False,
        )
    assert exc.value.code == ERR_CONTRADICTORY_ERROR_STATE


def test_attempt_budget_exhaustion():
    # Attempt 1 -> retry at next_attempt 2
    p1 = plan_read_retry(
        operation="attio_record_read",
        attempt=1,
        status_code=500,
        retry_after=None,
        now=BASE_TIME,
    )
    assert p1.decision == "retry"
    assert p1.next_attempt == 2
    assert p1.delay_seconds == 1.0

    # Attempt 2 -> retry at next_attempt 3
    p2 = plan_read_retry(
        operation="attio_record_read",
        attempt=2,
        status_code=500,
        retry_after=None,
        now=BASE_TIME,
    )
    assert p2.decision == "retry"
    assert p2.next_attempt == 3
    assert p2.delay_seconds == 2.0

    # Attempt 3 -> stop
    p3 = plan_read_retry(
        operation="attio_record_read",
        attempt=3,
        status_code=500,
        retry_after=None,
        now=BASE_TIME,
    )
    assert p3.decision == "stop"
    assert p3.next_attempt is None
    assert p3.delay_seconds is None
    assert p3.reason == REASON_MAX_ATTEMPTS_EXCEEDED

    # Attempt 4 (over budget) -> stop
    p4 = plan_read_retry(
        operation="attio_record_read",
        attempt=4,
        status_code=500,
        retry_after=None,
        now=BASE_TIME,
    )
    assert p4.decision == "stop"
    assert p4.reason == REASON_MAX_ATTEMPTS_EXCEEDED


def test_retry_after_seconds_parsing_and_no_downward_cap():
    # Advised delay (5s) > default backoff (1s) -> uses advised delay
    plan = plan_read_retry(
        operation="apollo_mailboxes_read",
        attempt=1,
        status_code=429,
        retry_after="5",
        now=BASE_TIME,
    )
    assert plan.decision == "retry"
    assert plan.delay_seconds == 5.0
    assert plan.reason == REASON_RETRY_AFTER_SECONDS

    # Advised delay (0s) < default backoff (1s) -> never caps downward; uses default backoff
    plan_low = plan_read_retry(
        operation="apollo_mailboxes_read",
        attempt=1,
        status_code=429,
        retry_after="0",
        now=BASE_TIME,
    )
    assert plan_low.decision == "retry"
    assert plan_low.delay_seconds == 1.0
    assert plan_low.reason == REASON_RETRY_AFTER_SECONDS


def test_retry_after_date_parsing_and_timezone_handling():
    # Future HTTP date: 7 seconds ahead
    future_date = "Wed, 28 Oct 2026 12:00:07 GMT"
    plan = plan_read_retry(
        operation="gmail_history_read",
        attempt=1,
        status_code=429,
        retry_after=future_date,
        now=BASE_TIME,
    )
    assert plan.decision == "retry"
    assert plan.delay_seconds == 7.0
    assert plan.reason == REASON_RETRY_AFTER_DATE

    # Past HTTP date -> clamped to 0 -> uses default backoff (1.0)
    past_date = "Wed, 28 Oct 2026 11:59:00 GMT"
    plan_past = plan_read_retry(
        operation="gmail_history_read",
        attempt=1,
        status_code=429,
        retry_after=past_date,
        now=BASE_TIME,
    )
    assert plan_past.decision == "retry"
    assert plan_past.delay_seconds == 1.0
    assert plan_past.reason == REASON_RETRY_AFTER_DATE

    # Non-GMT offset date (+0200) equivalent to 8 seconds ahead of BASE_TIME (12:00:00 UTC)
    # 14:00:08 +0200 == 12:00:08 UTC
    offset_date = "Wed, 28 Oct 2026 14:00:08 +0200"
    plan_offset = plan_read_retry(
        operation="gmail_history_read",
        attempt=1,
        status_code=429,
        retry_after=offset_date,
        now=BASE_TIME,
    )
    assert plan_offset.decision == "retry"
    assert plan_offset.delay_seconds == 8.0
    assert plan_offset.reason == REASON_RETRY_AFTER_DATE


def test_malformed_control_huge_naive_and_unicode_digits_fallback():
    cases = [
        "not-a-valid-header",
        "12\x003",
        "12\n3",
        "Wed, 28 Oct 2026 12:00:05",  # naive date
        "۹",  # Arabic-indic digit 9
        "১২",  # Bengali digits
        "9999999999999999999999999999",  # huge number
        "-5",  # negative number
        " " * 201,  # oversized header
    ]
    for bad_header in cases:
        plan = plan_read_retry(
            operation="attio_metadata_read",
            attempt=1,
            status_code=429,
            retry_after=bad_header,
            now=BASE_TIME,
        )
        assert plan.decision == "retry"
        assert plan.delay_seconds == 1.0
        assert plan.reason == REASON_RETRY_AFTER_FALLBACK


def test_inline_delay_and_budget_bounds_exact_and_plus_one():
    # Exact inline delay limit (10.0s) -> retry
    p_exact_inline = plan_read_retry(
        operation="apollo_credit_read",
        attempt=1,
        status_code=429,
        retry_after="10",
        now=BASE_TIME,
        elapsed_seconds=0.0,
    )
    assert p_exact_inline.decision == "retry"
    assert p_exact_inline.delay_seconds == 10.0
    assert p_exact_inline.next_attempt == 2

    # Inline delay limit exceeded (10.1s) -> defer
    # Using HTTP-date with 10.1 seconds difference to ceil to 11.0s or directly 11s integer
    p_over_inline = plan_read_retry(
        operation="apollo_credit_read",
        attempt=1,
        status_code=429,
        retry_after="11",
        now=BASE_TIME,
        elapsed_seconds=0.0,
    )
    assert p_over_inline.decision == "defer"
    assert p_over_inline.delay_seconds == 11.0
    assert p_over_inline.next_attempt is None
    assert p_over_inline.reason == REASON_DEFERRED_EXCEEDS_INLINE_LIMIT

    # Exact total budget limit: elapsed=20.0s, delay=10.0s -> sum=30.0s -> retry
    p_exact_budget = plan_read_retry(
        operation="apollo_credit_read",
        attempt=1,
        status_code=429,
        retry_after="10",
        now=BASE_TIME,
        elapsed_seconds=20.0,
    )
    assert p_exact_budget.decision == "retry"
    assert p_exact_budget.delay_seconds == 10.0
    assert p_exact_budget.next_attempt == 2

    # Total budget exceeded: elapsed=20.1s, delay=10.0s -> sum=30.1s -> defer
    p_over_budget = plan_read_retry(
        operation="apollo_credit_read",
        attempt=1,
        status_code=429,
        retry_after="10",
        now=BASE_TIME,
        elapsed_seconds=20.1,
    )
    assert p_over_budget.decision == "defer"
    assert p_over_budget.delay_seconds == 10.0
    assert p_over_budget.next_attempt is None
    assert p_over_budget.reason == REASON_DEFERRED_EXCEEDS_TOTAL_BUDGET


def test_argument_validation_and_type_safety():
    # Attempt cannot be bool or <= 0
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="apollo_credit_read",
            attempt=True,  # bool subclass of int
            status_code=500,
            retry_after=None,
            now=BASE_TIME,
        )
    assert exc.value.code == ERR_INVALID_ATTEMPT

    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="apollo_credit_read",
            attempt=0,
            status_code=500,
            retry_after=None,
            now=BASE_TIME,
        )
    assert exc.value.code == ERR_INVALID_ATTEMPT

    # status_code cannot be bool
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="apollo_credit_read",
            attempt=1,
            status_code=True,
            retry_after=None,
            now=BASE_TIME,
        )
    assert exc.value.code == ERR_INVALID_STATUS_CODE

    # status_code out of range
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="apollo_credit_read",
            attempt=1,
            status_code=99,
            retry_after=None,
            now=BASE_TIME,
        )
    assert exc.value.code == ERR_INVALID_STATUS_CODE

    # elapsed_seconds cannot be bool, negative, nan, or inf
    for bad_elapsed in [True, -1.0, float("nan"), float("inf")]:
        with pytest.raises(RetryInputError) as exc:
            plan_read_retry(
                operation="apollo_credit_read",
                attempt=1,
                status_code=500,
                retry_after=None,
                now=BASE_TIME,
                elapsed_seconds=bad_elapsed,
            )
        assert exc.value.code == ERR_INVALID_ELAPSED_SECONDS

    # now must be timezone-aware
    with pytest.raises(RetryInputError) as exc:
        plan_read_retry(
            operation="apollo_credit_read",
            attempt=1,
            status_code=500,
            retry_after=None,
            now=datetime.datetime(2026, 10, 28, 12, 0, 0),  # naive
        )
    assert exc.value.code == ERR_INVALID_NOW_TIMESTAMP


def test_determinism():
    args = dict(
        operation="attio_record_read",
        attempt=2,
        status_code=429,
        retry_after="6",
        now=BASE_TIME,
        elapsed_seconds=5.0,
    )
    plan1 = plan_read_retry(**args)
    plan2 = plan_read_retry(**args)
    assert plan1 == plan2
