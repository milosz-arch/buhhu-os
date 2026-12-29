import json
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from buhhu.integrations.gmail_reader import GmailReader, GmailReadError, read_into_store


@pytest.mark.parametrize('actual,accepted', [('owner@COMPANY.INVALID',True),
    ('Owner@company.invalid',False), ('other@company.invalid',False)])
def test_exact_mailbox_gate_preserves_local_case(wire,actual,accepted):
    wire.getresponse.return_value=response({'emailAddress':actual})
    client=reader()
    if accepted:
        assert client.verify_mailbox_exact()=='owner@company.invalid'
    else:
        with pytest.raises(GmailReadError,match='mailbox_identity_mismatch'):client.verify_mailbox_exact()
        with pytest.raises(GmailReadError,match='mailbox_not_verified'):client.get_raw_message(message_id='opaque')
    assert wire.request.call_count==1


def reader():
    return GmailReader('fictional-oauth-token', expected_email='owner@company.invalid',
                       query='in:anywhere from:buyer@company.invalid')


def response(body, status=200):
    item = Mock(status=status)
    item.read.return_value = json.dumps(body).encode()
    item.getheader.return_value = None
    return item


@pytest.fixture
def wire():
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        yield factory.return_value


def test_unverified_reader_performs_no_message_access(wire):
    client = reader()
    with pytest.raises(GmailReadError, match='mailbox_not_verified'): client.list_messages()
    with pytest.raises(GmailReadError, match='mailbox_not_verified'): client.get_raw_message(message_id='one')
    wire.request.assert_not_called()


def test_verified_get_only_query_and_token_are_encoded(wire):
    wire.getresponse.side_effect = [response({'emailAddress': 'OWNER@company.invalid'}),
                                   response({'messages': []})]
    client = reader()
    assert client.verify_mailbox() == 'owner@company.invalid'
    client.list_messages(page_token='token &q=injected', max_results=12)
    args = wire.request.call_args
    assert args.args[0] == 'GET'
    assert args.args[1].startswith('/gmail/v1/users/me/messages?')
    assert parse_qs(urlsplit(args.args[1]).query) == {
        'maxResults': ['12'], 'q': [client.query], 'pageToken': ['token &q=injected']}
    assert args.kwargs['headers']['Authorization'] == 'Bearer fictional-oauth-token'
    assert 'body' not in args.kwargs


@pytest.mark.parametrize('actual', ['other@company.invalid', None, 'owner@company.invalid\n', 'OWNER@company.ınvalid'])
def test_profile_mismatch_revokes_previous_readiness(wire, actual):
    wire.getresponse.side_effect = [response({'emailAddress': 'owner@company.invalid'}),
                                   response({'emailAddress': actual})]
    client = reader()
    client.verify_mailbox()
    with pytest.raises(GmailReadError): client.verify_mailbox()
    with pytest.raises(GmailReadError, match='mailbox_not_verified'): client.list_messages()
    assert wire.request.call_count == 2


def test_raw_id_and_url_segment_are_bound(wire):
    client = reader()
    wire.getresponse.side_effect = [response({'emailAddress': client.expected_email}),
                                   response({'id': 'opaque/a?format=full', 'raw': ''})]
    client.verify_mailbox()
    client.get_raw_message(message_id='opaque/a?format=full')
    assert wire.request.call_args.args == ('GET', '/gmail/v1/users/me/messages/opaque%2Fa%3Fformat%3Dfull?format=raw')


def test_raw_result_id_mismatch_fails(wire):
    wire.getresponse.side_effect = [response({'emailAddress': 'owner@company.invalid'}),
                                   response({'id': 'different', 'raw': ''})]
    client = reader(); client.verify_mailbox()
    with pytest.raises(GmailReadError, match='message_identity_mismatch'):
        client.get_raw_message(message_id='requested')


@pytest.mark.parametrize('status', [301, 302, 401, 403, 404, 429, 500])
def test_failure_has_no_redirect_retry_or_private_body(wire, status):
    wire.getresponse.return_value = response({'private': 'do not expose'}, status)
    with pytest.raises(GmailReadError) as caught: reader().verify_mailbox()
    assert 'private' not in str(caught.value) and 'fictional-oauth-token' not in str(caught.value)
    assert wire.request.call_count == 1 and wire.close.call_count == 1
    wire.getresponse.return_value.read.assert_not_called()


def test_response_byte_bound_is_enforced(wire):
    reply = response({})
    reply.read.return_value = b' ' * 65537
    wire.getresponse.return_value = reply
    with pytest.raises(GmailReadError, match='response_too_large'): reader().verify_mailbox()
    reply.read.assert_called_once_with(65537)


@pytest.mark.parametrize('payload', [b'not json', b'[]', b'\xff',
    b'{"emailAddress":"other@company.invalid","emailAddress":"owner@company.invalid"}'])
def test_malformed_json_is_safe(wire, payload):
    reply = response({}); reply.read.return_value = payload
    wire.getresponse.return_value = reply
    with pytest.raises(GmailReadError, match='invalid_response'): reader().verify_mailbox()


def test_transport_failure_is_bounded_and_closed(wire):
    wire.getresponse.side_effect = TimeoutError('private network info')
    with pytest.raises(GmailReadError, match='connection_failed'): reader().verify_mailbox()
    assert wire.close.call_count == 1


@pytest.mark.parametrize('token', ['', 'token\n', 'Bearer token', 'ą', 'x' * 8193])
def test_bad_token_is_rejected_before_network(wire, token):
    with pytest.raises(GmailReadError):
        GmailReader(token, expected_email='owner@company.invalid', query='in:inbox')
    wire.request.assert_not_called()


def test_write_capabilities_are_not_exposed():
    client = reader()
    for name in ('send', 'modify', 'delete', 'trash', 'mark_read', 'create_draft'):
        assert not hasattr(client, name)


def test_authorization_checked_before_profile_or_other_io():
    from buhhu.core import Forbidden
    store = Mock()
    store.tasks._owner.side_effect = Forbidden('not owner')
    client = Mock()
    with pytest.raises(Forbidden): read_into_store(client, store, object())
    client.verify_mailbox.assert_not_called()
    store.ingest_gmail_batch.assert_not_called()
