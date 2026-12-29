import base64
import json
from contextlib import ExitStack
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.core import Actor, Conflict, Forbidden
from buhhu.db import connect
from test_apollo_review_identity import fixture, evidence, inbound, record
from test_apollo_recipient_policy import E, WORKSPACE_ID


def runtime(service):
    return ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24,
                         attio_workspace_id=WORKSPACE_ID)


def response(data):
    r = Mock(status=200)
    r.read.return_value = json.dumps(data).encode()
    return r


def wire(stack, *, bad_message=False):
    proof = evidence()
    message = dict(proof['apollo_message'])
    if bad_message: message['contact_id'] = '9' * 24
    apollo, gmail = Mock(), Mock()
    apollo.getresponse.side_effect = [response(proof['profile']), response({'emailer_messages': [message]})]
    gmail.getresponse.side_effect = [response({'emailAddress': E.sender}), response(dict(
        id=proof['gmail_message_id'], threadId=proof['gmail_thread_id'],
        raw=base64.urlsafe_b64encode(proof['raw_message']).decode()))]
    def factory(host, **kwargs):
        assert host in ('api.apollo.io', 'gmail.googleapis.com') and kwargs == {'timeout': 10}
        return apollo if host == 'api.apollo.io' else gmail
    network = stack.enter_context(patch('http.client.HTTPSConnection', side_effect=factory))
    key = stack.enter_context(patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fictional-token'))
    oauth = stack.enter_context(patch('buhhu.integrations.gmail_oauth.load_gmail_credentials', return_value=Mock(token='fictional-oauth')))
    return apollo, gmail, network, key, oauth


def test_completed_observation_automatically_links_real_recipient_reply_without_sending(service, owner):
    saved, sending, _, = fixture(service, owner)
    sending.reset_mock()
    r = runtime(service)
    assert r.identity_status(owner, saved['review_id']) == {'status': 'not_observed'}
    with ExitStack() as stack:
        apollo, gmail, _, _, _ = wire(stack)
        def assert_no_review_lock(*args, **kwargs):
            with connect(service.database_url) as conn:
                conn.execute('SELECT id FROM apollo_draft_reviews WHERE id=%s FOR UPDATE NOWAIT',
                             (saved['review_id'],)).fetchone()
        apollo.request.side_effect = assert_no_review_lock
        result = r.observe(owner, saved['review_id'])
    assert result['status'] == 'completed' and result['identity_status'] == 'identity_observed'
    assert apollo.request.call_count == gmail.request.call_count == 2
    assert all(c.args[0] == 'GET' for c in apollo.request.call_args_list + gmail.request.call_args_list)
    assert r.identity_status(owner, saved['review_id']) == {'status': 'identity_observed', 'proof_kind': 'fixed_host_read'}
    event = inbound(service, owner)
    route = r.route_reply(owner, event_key=event)
    assert route['route']['status'] == 'candidate' and route['person_sync_key'] == 'req-person-1'
    assert not route['business_processed'] and not route['stop_requested']
    sending.send_now.assert_not_called()
    with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('Local replay only')):
        assert r.observe_identity(owner, saved['review_id'], expected_digest=saved['digest'])['status'] == 'identity_observed'


@pytest.mark.parametrize('case', ['stale', 'nonowner', 'not_completed', 'wrong_account'])
def test_local_gates_precede_keys_and_network(service, owner, case):
    saved, _, _ = fixture(service, owner)
    r = runtime(service)
    actor = Actor('intruder', 'human') if case == 'nonowner' else owner
    wanted = '0' * 64 if case == 'stale' else saved['digest']
    if case == 'not_completed':
        with connect(service.database_url) as conn:
            conn.execute("UPDATE apollo_send_attempts SET status='accepted'")
    if case == 'wrong_account':
        r = ApolloRuntime(service, expected_email='other@company.invalid', team_id='5' * 24,
                          attio_workspace_id=WORKSPACE_ID)
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key, patch('http.client.HTTPSConnection') as network:
        with pytest.raises((Forbidden, Conflict)):
            r.observe_identity(actor, saved['review_id'], expected_digest=wanted)
        key.assert_not_called(); network.assert_not_called()


def test_failed_identity_read_preserves_completed_send_and_does_not_guess(service, owner):
    saved, sending, _ = fixture(service, owner)
    sending.reset_mock()
    with ExitStack() as stack:
        apollo, gmail, _, _, oauth = wire(stack, bad_message=True)
        result = runtime(service).observe(owner, saved['review_id'])
    assert result['status'] == 'completed' and result['identity_status'] == 'held'
    assert result['identity_reason'] == 'sent_identity_unconfirmed'
    oauth.assert_not_called(); gmail.request.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n'] == 0
        assert conn.execute('SELECT status FROM apollo_send_attempts').fetchone()['status'] == 'completed'
    sending.send_now.assert_not_called()


def test_historical_owner_diagnostic_provenance_is_not_rewritten(service, owner):
    saved, _, ledger = fixture(service, owner)
    record(ledger, owner, saved, proof_kind='owner_diagnostic')
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key:
        result = runtime(service).observe_identity(owner, saved['review_id'], expected_digest=saved['digest'])
    assert result == {'status': 'identity_observed', 'proof_kind': 'owner_diagnostic'}
    key.assert_not_called()


def test_protected_http_displays_persisted_identity_and_offers_only_read_refresh(service, owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running, request, bootstrap, Forms
    saved, _, _ = fixture(service, owner)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=runtime(service))
    path = '/apollo-review?id=' + saved['review_id']
    with running(server):
        with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('GET must be local')):
            assert request(server, path=path)[0] == 403
            cookie = bootstrap(server)
            status, _, body = request(server, path=path, cookie=cookie)
            assert status == 200 and 'Sprawdź powiązanie z Gmailem' in body
            assert 'value="send_once"' not in body
            forms = Forms(); forms.feed(body)
            assert 'name="operation" value="observe"' in body
            action = dict(forms.forms[-1], operation='observe')
            assert set(action) == {'csrf', 'review_id', 'expected_digest', 'operation'}
        with ExitStack() as stack:
            apollo, gmail, _, key, _ = wire(stack)
            assert request(server,'POST','/apollo-execute',data=action,cookie=cookie)[0] == 403
            key.assert_not_called()
            assert request(server,'POST','/apollo-execute',data=action,cookie=cookie,origin=server.origin)[0] == 303
            assert all(c.args[0] == 'GET' for c in apollo.request.call_args_list + gmail.request.call_args_list)
        with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('GET must remain local')):
            status, _, body = request(server,path=path,cookie=cookie)
        assert status == 200 and 'Wiadomość powiązana z identyfikatorami Gmaila' in body
        assert 'value="send_once"' not in body and 'value="observe"' not in body
