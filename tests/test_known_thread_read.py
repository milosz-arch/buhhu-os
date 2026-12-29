"""Persisted sent identity → Gmail thread → RAW → InboundStore → reply inbox.

Real PostgreSQL, real GmailReader over fake HTTPS. No mailbox scan, send or stop.
"""
import base64
import json
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.core import Actor, Forbidden
from buhhu.db import connect
from buhhu.integrations.gmail_reader import GmailReader, GmailReadError
from test_apollo_review_identity import fixture, record
from test_apollo_recipient_policy import E, WORKSPACE_ID


def reply_raw(mid='reply-id'):
    return ('From: ' + E.recipient + '\r\nTo: ' + E.sender + '\r\nMessage-ID: <' + mid + '@example.invalid>'
            '\r\nIn-Reply-To: <fixture@example.invalid>\r\nSubject: Re: Fixture\r\n\r\nHello').encode()


def response(data, status=200):
    r = Mock(status=status)
    r.read.return_value = json.dumps(data).encode()
    r.getheader.return_value = None
    return r


def gmail(thread_messages, *, mailbox=None, raw_thread='gmail-thread'):
    """Fake Gmail host keyed by path; records every request."""
    calls = []
    def route(method, path, headers=None):
        calls.append((method, path))
    conn = Mock()
    conn.request.side_effect = route
    def answer():
        method, path = calls[-1]
        assert method == 'GET'
        if path == '/gmail/v1/users/me/profile':
            return response({'emailAddress': mailbox or E.sender})
        if path.startswith('/gmail/v1/users/me/threads/'):
            return response({'id': 'gmail-thread', 'messages': thread_messages})
        mid = path.split('/messages/')[1].split('?')[0]
        return response({'id': mid, 'threadId': raw_thread,
                         'raw': base64.urlsafe_b64encode(reply_raw(mid)).decode()})
    conn.getresponse.side_effect = answer
    def factory(host, **kwargs):
        assert host == 'gmail.googleapis.com'
        return conn
    return calls, factory


def runtime(service):
    return ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24, attio_workspace_id=WORKSPACE_ID)


def ready(service, owner):
    saved, transport, ledger = fixture(service, owner)
    record(ledger, owner, saved)
    transport.reset_mock()
    return saved, transport


THREAD = [dict(id='gmail-message', threadId='gmail-thread', labelIds=['SENT']),
          dict(id='reply-id', threadId='gmail-thread', labelIds=['INBOX', 'UNREAD']),
          dict(id='own-followup', threadId='gmail-thread', labelIds=['SENT'])]


def run(service, owner, thread=THREAD, **kwargs):
    calls, factory = gmail(thread, **kwargs)
    with patch('http.client.HTTPSConnection', side_effect=factory), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')), \
            patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('No Apollo access')):
        return runtime(service).read_known_threads(owner), calls


def test_known_thread_reply_is_staged_once_and_routes_without_send(service, owner):
    saved, transport = ready(service, owner)
    first, calls = run(service, owner)
    assert first['threads_checked'] == 1 and first['fetched'] == 1 and first['inserted'] == 1
    assert not first['classified'] and not first['sent']
    raw_paths = [p for _, p in calls if '/messages/' in p]
    assert raw_paths == ['/gmail/v1/users/me/messages/reply-id?format=raw']
    assert not any('/messages?' in p for _, p in calls)  # no mailbox listing/scan
    second, calls = run(service, owner)
    assert second['fetched'] == 0 and not [p for _, p in calls if '/messages/' in p]
    r = runtime(service)
    inbox = r.reply_inbox(owner)
    assert len(inbox['items']) == 1
    route = r.route_reply(owner, event_key=inbox['items'][0]['event_key'])
    assert route['route']['status'] == 'candidate' and not route['stop_requested']
    transport.send_now.assert_not_called()


def test_no_identity_and_no_saved_key_means_no_gmail_or_network(service, owner):
    fixture(service, owner)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=Forbidden('No key')), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials') as oauth, \
            patch('http.client.HTTPSConnection') as network:
        result = runtime(service).read_known_threads(owner)
    assert result['threads_checked'] == 0 and result['fetched'] == 0
    assert result['identities_acquired'] == 0 and result['identities_held'] == ['identity_unconfirmed']
    oauth.assert_not_called(); network.assert_not_called()


def identity_evidence():
    from test_apollo_review_identity import evidence
    from buhhu.integrations.apollo_sent_readback import ApolloSentReadback
    proof = evidence()
    proof.pop('proof_kind')
    return proof, ApolloSentReadback


def test_delayed_identity_is_acquired_by_the_same_read_then_reply_routes(service, owner):
    saved, transport, _ = fixture(service, owner)
    transport.reset_mock()
    proof, reader = identity_evidence()
    calls, factory = gmail(THREAD)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fictional-key'), \
            patch.object(reader, 'read', return_value=dict(proof, observation={})) as read, \
            patch('http.client.HTTPSConnection', side_effect=factory), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')):
        first = runtime(service).read_known_threads(owner)
        second = runtime(service).read_known_threads(owner)
    assert first['identities_acquired'] == 1 and first['identities_held'] == [] and first['inserted'] == 1
    assert second['identities_acquired'] == 0 and read.call_count == 1
    r = runtime(service)
    route = r.route_reply(owner, event_key=r.reply_inbox(owner)['items'][0]['event_key'])
    assert route['route']['status'] == 'candidate'
    transport.send_now.assert_not_called()


def test_provider_ids_still_missing_are_reported_and_keep_send_state(service, owner):
    from buhhu.integrations.apollo_sequence_stop import ApolloStopError
    saved, transport, _ = fixture(service, owner)
    transport.reset_mock()
    _, reader = identity_evidence()
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fictional-key'), \
            patch.object(reader, 'read', side_effect=ApolloStopError('provider_identity_missing')), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials') as oauth:
        result = runtime(service).read_known_threads(owner)
    assert result['identities_held'] == ['provider_identity_missing'] and result['threads_checked'] == 0
    oauth.assert_not_called(); transport.send_now.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT status FROM apollo_send_attempts').fetchone()['status'] == 'completed'
        assert conn.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n'] == 0


def test_release_form_offers_only_the_action_valid_in_each_state(service, owner):
    from datetime import datetime, timedelta, timezone
    from buhhu.bd.apollo_send_grants import ApolloSendGrants
    from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
    from buhhu.bd.review_server import render_apollo_review
    from test_apollo_send_attempts import setup
    saved, _, runner = setup(service, owner)
    grants = ApolloSendGrants(service)
    review = ApolloDraftReviews(service).get(owner, saved['review_id'])
    no_grant = render_apollo_review(review, 'csrf', execution_enabled=True, send_enabled=True)
    assert 'value="grant"' in no_grant and 'value="revoke"' not in no_grant
    active = render_apollo_review(review, 'csrf', grant=grants.get(owner, saved['review_id']), execution_enabled=True, send_enabled=True)
    assert 'value="grant"' not in active and 'value="revoke"' in active and 'name="expires_at" value=""' in active
    runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])
    attempted = render_apollo_review(review, 'csrf', attempt=runner.get(owner, saved['review_id']), grant=grants.get(owner, saved['review_id']), execution_enabled=True, send_enabled=True)
    assert 'value="grant"' not in attempted and 'value="revoke"' not in attempted and 'value="observe"' in attempted
    grants.revoke(owner, saved['review_id'])
    revoked = render_apollo_review(review, 'csrf', grant=grants.get(owner, saved['review_id']), execution_enabled=True, send_enabled=True)
    assert 'value="grant"' not in revoked and 'value="revoke"' not in revoked and 'zużyta' in revoked


def test_non_owner_cannot_read(service, owner):
    ready(service, owner)
    with patch('buhhu.integrations.gmail_oauth.load_gmail_credentials') as oauth:
        with pytest.raises(Forbidden):
            runtime(service).read_known_threads(Actor('intruder', 'human'))
    oauth.assert_not_called()


def test_wrong_mailbox_stops_before_thread_reads(service, owner):
    ready(service, owner)
    calls, factory = gmail(THREAD, mailbox='other@company.invalid')
    with patch('http.client.HTTPSConnection', side_effect=factory), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')):
        with pytest.raises(GmailReadError):
            runtime(service).read_known_threads(owner)
    assert [p for _, p in calls] == ['/gmail/v1/users/me/profile']


def test_raw_from_other_thread_is_not_staged(service, owner):
    ready(service, owner)
    result, _ = run(service, owner, raw_thread='other-thread')
    assert result['fetched'] == 0 and result['thread_errors'] == ['thread_identity_mismatch']
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM inbound_messages').fetchone()['n'] == 0


def test_message_limit_is_reported(service, owner):
    ready(service, owner)
    many = [dict(id='r%d' % i, threadId='gmail-thread', labelIds=['INBOX']) for i in range(25)]
    calls, factory = gmail(many)
    with patch('http.client.HTTPSConnection', side_effect=factory), \
            patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')):
        result = runtime(service).read_known_threads(owner, max_messages=3)
    assert result['fetched'] == 3 and result['more_messages']


@pytest.mark.parametrize('payload', [
    {'id': 'other', 'messages': [{'id': 'a', 'threadId': 'other'}]},
    {'id': 't', 'messages': []},
    {'id': 't', 'messages': [{'id': 'a', 'threadId': 'x'}]},
    {'id': 't', 'messages': [{'id': 'a', 'threadId': 't'}, {'id': 'a', 'threadId': 't'}]},
    {'id': 't', 'messages': [{'id': 'a', 'threadId': 't', 'labelIds': 'INBOX'}]},
])
def test_thread_response_shape_is_strict(payload):
    reader = GmailReader('fictional', expected_email=E.sender, query='in:anywhere')
    reader._verified = True
    with patch.object(reader, '_get', return_value=payload):
        with pytest.raises(GmailReadError):
            reader.get_thread_minimal(thread_id='t')


def test_http_refresh_requires_session_csrf_origin_and_exact_fields(service, owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running, request, bootstrap
    ready(service, owner)
    calls, factory = gmail(THREAD)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=runtime(service))
    path = '/apollo-replies-refresh'
    with running(server):
        cookie = bootstrap(server)
        assert 'action="/apollo-replies-refresh"' in request(server, path='/apollo-replies', cookie=cookie)[2]
        with patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', side_effect=AssertionError('No read')):
            assert request(server, 'POST', path, data={'csrf': server.csrf_token}, cookie=cookie)[0] == 403
            assert request(server, 'POST', path, data={'csrf': 'wrong'}, cookie=cookie, origin=server.origin)[0] == 403
            assert request(server, 'POST', path, data={'csrf': server.csrf_token, 'x': '1'}, cookie=cookie, origin=server.origin)[0] == 400
        with patch('http.client.HTTPSConnection', side_effect=factory), \
                patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')):
            status, _, body = request(server, 'POST', path, data={'csrf': server.csrf_token}, cookie=cookie, origin=server.origin)
        assert status == 200 and 'Nowe zapisane: 1' in body
        assert 'Odpowiedź odebrana' in request(server, path='/apollo-replies', cookie=cookie)[2]
