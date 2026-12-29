import base64
from copy import deepcopy
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from buhhu.integrations.apollo_sent_readback import ApolloSentReadback
from buhhu.integrations.apollo_sequence_stop import ApolloStopError
from test_apollo_sent_identity import E, RAW, fixture


def wiring(*, enabled=True, subject='Owned subject &page=500'):
    data = fixture()
    message = dict(data['apollo_message'], body_text='private irrelevant body')
    request = Mock(side_effect=[data['profile'], {'emailer_messages': [message]}])
    gmail = Mock()
    gmail.verify_mailbox_exact.return_value = E.sender
    gmail.get_raw_message.return_value = dict(id=data['gmail_message_id'],
        threadId=data['gmail_thread_id'], raw=base64.urlsafe_b64encode(RAW).decode())
    factory = Mock(return_value=gmail)
    adapter = ApolloSentReadback(request, factory, expected=E, subject=subject, allow_reads=enabled)
    return adapter, request, factory, gmail, message


def test_scoped_search_matches_exact_id_and_returns_minimized_proof():
    adapter, request, factory, gmail, _ = wiring()
    result = adapter.read()
    assert result['observation']['status'] == 'identity_observed'
    assert result['observation']['send_authorized'] is False
    assert 'body_text' not in result['apollo_message'] and result['raw_message'] == RAW
    assert request.call_args_list[0].args == ('GET', '/api/v1/users/api_profile')
    method, path = request.call_args_list[1].args
    assert method == 'GET' and urlsplit(path).path == '/api/v1/emailer_messages/search'
    assert parse_qs(urlsplit(path).query) == {'q_keywords': [adapter.subject], 'page': ['1'], 'per_page': ['100']}
    factory.assert_called_once_with()
    gmail.verify_mailbox_exact.assert_called_once_with()
    gmail.get_raw_message.assert_called_once_with(message_id='gmail-message')


def test_disabled_makes_zero_calls():
    adapter, request, factory, _, _ = wiring(enabled=False)
    with pytest.raises(ApolloStopError, match='reads_disabled'): adapter.read()
    request.assert_not_called(); factory.assert_not_called()


@pytest.mark.parametrize('kwargs', [dict(subject=''), dict(subject='x\nsecret'),
    dict(subject='x' * 999), dict(allow_reads=1), dict(expected={}), dict(request_json=None),
    dict(gmail_reader_factory=None)])
def test_invalid_configuration_before_io(kwargs):
    request, factory = Mock(), Mock()
    args = dict(request_json=request, gmail_reader_factory=factory, expected=E, subject='Owned', allow_reads=False)
    args.update(kwargs)
    with pytest.raises(ApolloStopError): ApolloSentReadback(**args)
    request.assert_not_called(); factory.assert_not_called()


@pytest.mark.parametrize('change', [dict(id='9' * 24), dict(team_id='9' * 24),
    dict(email='Owner@example.invalid'), dict(email=None)])
def test_wrong_apollo_profile_prevents_search_and_gmail(change):
    adapter, request, factory, _, _ = wiring()
    request.side_effect = [dict(fixture()['profile'], **change)]
    with pytest.raises(ApolloStopError, match='apollo_profile_unverified'): adapter.read()
    assert request.call_count == 1
    factory.assert_not_called()


@pytest.mark.parametrize('case', ['missing', 'wrong_id_same_subject', 'duplicate', 'too_many', 'wrong_shape'])
def test_search_never_uses_subject_as_identity_or_falls_back(case):
    adapter, request, factory, _, message = wiring()
    rows = [message]
    if case == 'missing': rows = []
    if case == 'wrong_id_same_subject': rows = [dict(message, id='9' * 24, subject=adapter.subject)]
    if case == 'duplicate': rows = [message, deepcopy(message)]
    if case == 'too_many': rows = [message] * 101
    if case == 'wrong_shape': rows = {'private': 'payload'}
    request.side_effect = [fixture()['profile'], {'emailer_messages': rows}]
    with pytest.raises(ApolloStopError, match='apollo_search_unverified'): adapter.read()
    assert request.call_count == 2
    factory.assert_not_called()


@pytest.mark.parametrize('field,value', [('status', 'scheduled'), ('user_id', '9' * 24),
    ('email_account_id', '9' * 24), ('contact_id', '9' * 24),
    ('from_email', 'Owner@example.invalid'), ('to_email', 'other@example.invalid'),
    ('provider_message_id', None), ('provider_thread_id', ''), ('provider_message_id', '../'),
    ('provider_thread_id', 'secret\nvalue')])
def test_wrong_message_or_missing_provider_ids_prevents_gmail(field, value):
    adapter, request, factory, _, message = wiring()
    # Slash is an opaque, URL-encoded Gmail ID; use a forbidden path-only ID.
    if value == '../': value = '..'
    message[field] = value
    request.side_effect = [fixture()['profile'], {'emailer_messages': [message]}]
    with pytest.raises(ApolloStopError): adapter.read()
    factory.assert_not_called()


@pytest.mark.parametrize('field,value', [('id', 'other'), ('threadId', 'other'), ('raw', 'bad!')])
def test_wrong_gmail_response_never_produces_identity(field, value):
    adapter, _, _, gmail, _ = wiring()
    gmail.get_raw_message.return_value[field] = value
    with pytest.raises(ApolloStopError, match='gmail_raw_unverified'): adapter.read()


def test_raw_spoofed_envelope_is_held():
    adapter, _, _, gmail, _ = wiring()
    gmail.get_raw_message.return_value['raw'] = base64.urlsafe_b64encode(RAW.replace(b'buyer@', b'wrong@')).decode()
    with pytest.raises(ApolloStopError, match='identity_evidence_held'): adapter.read()


def test_transport_errors_do_not_leak_payloads_or_retry():
    adapter, request, factory, _, _ = wiring()
    request.side_effect = OSError('private-token private-payload')
    with pytest.raises(ApolloStopError) as error: adapter.read()
    assert str(error.value) == 'apollo_profile_unverified' and request.call_count == 1
    factory.assert_not_called()


def test_domain_case_is_accepted_without_changing_local_part():
    adapter, request, _, _, message = wiring()
    data = fixture()
    data['profile']['email'] = 'owner@EXAMPLE.INVALID'
    message['to_email'] = 'buyer@EXAMPLE.INVALID'
    request.side_effect = [data['profile'], {'emailer_messages': [message]}]
    assert adapter.read()['observation']['status'] == 'identity_observed'


@pytest.mark.parametrize('mailbox', [E.recipient, 'Owner@example.invalid', None])
def test_wrong_gmail_mailbox_prevents_raw_access(mailbox):
    adapter, _, _, gmail, _ = wiring()
    gmail.verify_mailbox_exact.return_value = mailbox
    with pytest.raises(ApolloStopError, match='gmail_identity_unverified'): adapter.read()
    gmail.get_raw_message.assert_not_called()


def search_calls(request):
    return [call.args for call in request.call_args_list if '/emailer_messages/search?' in call.args[1]]


def page_rows(adapter, page):
    # Distinct IDs; identical subject text must never establish identity.
    return [dict(id=f'{page * 100 + index:024x}', subject=adapter.subject) for index in range(100)]


@pytest.mark.parametrize('target_page', [1, 3, 5])
def test_exact_id_on_later_page_stops_without_reading_future_pages(target_page):
    adapter, request, factory, _, message = wiring()
    pages = [page_rows(adapter, page) for page in range(1, target_page + 1)]
    pages[-1][50] = message
    request.side_effect = [fixture()['profile']] + [{'emailer_messages': rows} for rows in pages]
    assert adapter.read()['observation']['status'] == 'identity_observed'
    calls = search_calls(request)
    assert len(calls) == target_page
    for page, (method, path) in enumerate(calls, 1):
        assert method == 'GET'
        assert urlsplit(path).path == '/api/v1/emailer_messages/search'
        assert parse_qs(urlsplit(path).query) == {
            'q_keywords': [adapter.subject], 'page': [str(page)], 'per_page': ['100']}
    factory.assert_called_once_with()


def test_exact_id_outside_five_page_budget_is_held_without_gmail():
    adapter, request, factory, _, message = wiring()
    # A sixth page exists but must never be requested.
    request.side_effect = [fixture()['profile']] + [
        {'emailer_messages': page_rows(adapter, page)} for page in range(1, 6)
    ] + [{'emailer_messages': [message]}]
    with pytest.raises(ApolloStopError, match='^apollo_search_unverified$'):
        adapter.read()
    assert len(search_calls(request)) == 5
    factory.assert_not_called()


@pytest.mark.parametrize('size', [0, 1, 99])
def test_short_page_ends_search_without_reading_another_page(size):
    adapter, request, factory, _, message = wiring()
    request.side_effect = [fixture()['profile'], {'emailer_messages': page_rows(adapter, 1)},
        {'emailer_messages': page_rows(adapter, 2)[:size]}, {'emailer_messages': [message]}]
    with pytest.raises(ApolloStopError, match='^apollo_search_unverified$'):
        adapter.read()
    assert len(search_calls(request)) == 2
    factory.assert_not_called()


def test_complete_matching_page_is_checked_for_duplicate_exact_id():
    adapter, request, factory, _, message = wiring()
    rows = page_rows(adapter, 3)
    rows[0], rows[99] = message, deepcopy(message)
    request.side_effect = [fixture()['profile'],
        {'emailer_messages': page_rows(adapter, 1)},
        {'emailer_messages': page_rows(adapter, 2)}, {'emailer_messages': rows}]
    with pytest.raises(ApolloStopError, match='^apollo_search_unverified$'):
        adapter.read()
    assert len(search_calls(request)) == 3
    factory.assert_not_called()


@pytest.mark.parametrize('bad_page', [None, {}, {'emailer_messages': None},
    {'emailer_messages': [None]}, {'emailer_messages': [{}] * 101}])
def test_malformed_later_page_is_held_without_more_calls(bad_page):
    adapter, request, factory, _, _ = wiring()
    request.side_effect = [fixture()['profile'], {'emailer_messages': page_rows(adapter, 1)}, bad_page]
    with pytest.raises(ApolloStopError, match='^apollo_search_unverified$'):
        adapter.read()
    assert len(search_calls(request)) == 2
    factory.assert_not_called()


def test_later_page_transport_failure_is_safe_and_not_retried():
    adapter, request, factory, _, _ = wiring()
    request.side_effect = [fixture()['profile'], {'emailer_messages': page_rows(adapter, 1)},
                           OSError('private-token private-payload')]
    with pytest.raises(ApolloStopError) as error:
        adapter.read()
    assert str(error.value) == 'apollo_search_unverified'
    assert len(search_calls(request)) == 2
    factory.assert_not_called()


def test_matching_id_with_wrong_binding_is_not_replaced_by_a_later_candidate():
    adapter, request, factory, _, message = wiring()
    request.side_effect = [fixture()['profile'], {'emailer_messages': page_rows(adapter, 1)},
        {'emailer_messages': [dict(message, contact_id='9' * 24)]}, {'emailer_messages': [message]}]
    with pytest.raises(ApolloStopError, match='^sent_identity_unconfirmed$'):
        adapter.read()
    assert len(search_calls(request)) == 2
    factory.assert_not_called()
