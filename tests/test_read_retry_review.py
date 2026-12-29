from datetime import datetime, timezone, tzinfo
from dataclasses import FrozenInstanceError

import pytest

from buhhu.integrations.read_retry import plan_read_retry, RetryInputError


NOW = datetime(2026, 10, 28, 12, tzinfo=timezone.utc)


def plan(**changes):
    return plan_read_retry(**({'operation': 'apollo_profile_read', 'attempt': 1,
                               'status_code': 429, 'retry_after': None, 'now': NOW} | changes))


def test_future_http_date_beyond_a_day_is_not_silently_shortened():
    result = plan(retry_after='Fri, 30 Oct 2026 12:00:00 GMT')
    assert result.decision == 'defer' and result.delay_seconds == 172800
    assert result.next_attempt is None


@pytest.mark.parametrize('value', ['\t5', '5\r\n', ' 5\x85', ' ' * 201 + '5', '5\x00'])
def test_raw_header_controls_and_size_cannot_be_trimmed_away(value):
    result = plan(retry_after=value)
    assert result.reason == 'REASON_RETRY_AFTER_FALLBACK'


def test_leading_zero_seconds_and_ordinary_spaces_remain_valid():
    assert plan(retry_after=' 0000000005 ').delay_seconds == 5
    assert plan(retry_after='0' * 199 + '5').delay_seconds == 5


def test_naive_masquerading_timezone_is_rejected():
    class NoOffset(tzinfo):
        def utcoffset(self, dt):
            return None
    with pytest.raises(RetryInputError, match='ERR_INVALID_NOW_TIMESTAMP'):
        plan(now=NOW.replace(tzinfo=NoOffset()))


def test_unrepresentable_elapsed_integer_has_safe_error():
    with pytest.raises(RetryInputError, match='ERR_INVALID_ELAPSED_SECONDS'):
        plan(elapsed_seconds=10 ** 10000)


@pytest.mark.parametrize('operation', ['apollo_send', 'gmail_message_send', 'apollo_enroll', 'approve', 'unknown'])
@pytest.mark.parametrize('status,error', [(429, False), (None, True)])
def test_writes_cannot_retry_even_when_provider_recommends_a_wait(operation, status, error):
    result = plan(operation=operation, status_code=status, transport_error=error, retry_after='5')
    assert result.decision == 'stop' and result.delay_seconds is None and result.next_attempt is None


def test_plan_is_frozen_and_deterministic():
    first = plan()
    assert first == plan()
    with pytest.raises(FrozenInstanceError):
        first.decision = 'stop'
