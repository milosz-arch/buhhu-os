"""PostgreSQL + fake HTTP only; no credentials, live panel or provider calls."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.bd.apollo_outreach_intake import ApolloOutreachIntake, FixedHostOutreachTransport
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.integrations.apollo_sequence_stop import ApolloStopError, NotDispatched
from buhhu.integrations.attio_records import RecordReceipt
from test_apollo_draft_check import E, payload
from test_attio_sync_intents import (fake_client, prepare_company, prepare_person,
    WORKSPACE_ID, OBJECT_IDS, COMPANY_RECORD_ID)


@pytest.fixture
def intake(service, owner):
    source = service.create(owner, title='Owned outreach source')['id']
    client = fake_client()
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID,
        OBJECT_IDS['companies'], COMPANY_RECORD_ID, True)
    sync = AttioSyncIntents(service, client=client, enabled=True)
    prepare_company(service, owner, client=client, source_task_id=source)
    sync.run_once(owner, 'req-comp-1')
    prepare_person(service, owner, client=client, source_task_id=source,
        fields=dict(email=E.recipient, first_name='Test', last_name='Person', full_name='Test Person',
                    company_record_id=COMPANY_RECORD_ID))
    sync.run_once(owner, 'req-person-1')
    policy = ApolloRecipientPolicy(service, workspace_id=WORKSPACE_ID)
    policy.prepare(owner, company_sync_key='req-comp-1', person_sync_key='req-person-1', reason='Fixture')
    transport = Mock()
    def request(method, path, body=None):
        if (method, path) == ('GET', '/api/v1/users/api_profile'):
            return dict(id=E.user_id, team_id='5' * 24, email=E.sender)
        if (method, path) == ('GET', '/api/v1/contacts/' + E.contact_id):
            return {'contact': dict(id=E.contact_id, email=E.recipient)}
        assert (method, path) == ('POST', '/api/v1/emailer_messages')
        with connect(service.database_url) as conn:
            assert conn.execute('SELECT count(*) AS n FROM audit_events WHERE kind=%s',
                (ApolloOutreachIntake.CLAIM,)).fetchone()['n'] >= 1
        response = payload()
        response['emailer_message']['body_html'] += '<p>Provider signature</p>'
        return response
    transport.request_json.side_effect = request
    factory = Mock(return_value=transport)
    runner = ApolloOutreachIntake(policy, team_id='5' * 24, user_id=E.user_id,
        email_account_id=E.email_account_id, sender=E.sender, transport_factory=factory)
    args = dict(request_key='outreach-1', source_task_id=source, person_sync_key='req-person-1',
        contact_id=E.contact_id, subject=E.subject, body_html=E.body_html, reason='Owner draft request')
    return runner, factory, transport, args


def posts(transport):
    return [call for call in transport.request_json.call_args_list if call.args[0] == 'POST']


@pytest.mark.parametrize('fields,status', [
    (dict(click_tracking_enabled=None, open_tracking_enabled=None), 'prepared'),  # observed on live Apollo
    (dict(click_tracking_enabled=False, open_tracking_enabled=None), 'prepared'),
    (dict(click_tracking_enabled=True, open_tracking_enabled=None), 'uncertain'),
    (dict(click_tracking_enabled=None, open_tracking_enabled=True), 'uncertain'),
    (dict(click_tracking_enabled=None, open_tracking_enabled=None, enable_tracking=True), 'uncertain'),
])
def test_tracking_off_accepts_live_null_and_any_tracking_on_is_not_prepared(intake, service, owner, fields, status):
    runner, _, transport, args = intake
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        response = original(method, path, body)
        if method == 'POST':
            response['emailer_message'].update(fields)
        return response
    transport.request_json.side_effect = request
    assert runner.prepare(owner, **args)['status'] == status
    assert len(posts(transport)) == 1
    with connect(service.database_url) as conn:
        count = conn.execute('SELECT count(*) AS n FROM apollo_draft_reviews').fetchone()['n']
    assert count == (1 if status == 'prepared' else 0)


def test_exact_draft_review_binding_no_decision_release_send_or_activation(intake, service, owner):
    runner, factory, transport, args = intake
    result = runner.prepare(owner, **args)
    assert result['status'] == 'prepared' and result['send_authorized'] is False
    assert len(result['digest']) == 64
    assert runner.prepare(owner, **args) == result
    factory.assert_called_once()
    assert len(posts(transport)) == 1
    assert posts(transport)[0].args == ('POST', '/api/v1/emailer_messages', dict(
        contact_id=E.contact_id, subject=E.subject, body_html=E.body_html,
        recipients=[dict(email=E.recipient, contact_id=E.contact_id, recipient_type_cd='to')],
        enable_tracking=False, attachment_ids=[]))
    transport.send_now.assert_not_called()
    with connect(service.database_url) as conn:
        review = conn.execute('SELECT * FROM apollo_draft_reviews WHERE id=%s', (result['review_id'],)).fetchone()
        assert review['decision'] is None
        assert review['snapshot']['expectation']['body_html'] == E.body_html + '<p>Provider signature</p>'
        binding = conn.execute('SELECT * FROM apollo_review_recipients WHERE review_id=%s', (result['review_id'],)).fetchone()
        assert binding['person_sync_key'] == args['person_sync_key'] and binding['review_digest'] == result['digest']
        assert conn.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state'] == 'paused'
        for table in ('apollo_send_grants', 'apollo_send_attempts'):
            assert conn.execute('SELECT count(*) AS n FROM ' + table).fetchone()['n'] == 0


@pytest.mark.parametrize('case', ['no_controls', 'company_suppressed', 'contact_suppressed',
    'stopped', 'human_owned', 'wrong_workspace', 'unlinked', 'changed_target', 'changed_record',
    'changed_email', 'source_mismatch'])
def test_local_blocks_before_key_factory_and_network(intake, service, owner, case):
    runner, factory, transport, args = intake
    with connect(service.database_url) as conn:
        if case == 'no_controls': conn.execute('DELETE FROM apollo_recipient_controls')
        elif case == 'company_suppressed': conn.execute('UPDATE apollo_company_controls SET suppressed=true')
        elif case == 'contact_suppressed': conn.execute('UPDATE apollo_recipient_controls SET suppressed=true')
        elif case in ('stopped', 'human_owned'): conn.execute('UPDATE apollo_recipient_controls SET state=%s', (case,))
        elif case == 'wrong_workspace': conn.execute("UPDATE apollo_recipient_controls SET workspace_id='00000000-0000-4000-8000-000000000099'")
        elif case == 'unlinked': conn.execute("UPDATE attio_sync_intents SET status='uncertain',receipt=NULL WHERE object_slug='people'")
        elif case == 'changed_target': conn.execute("UPDATE attio_sync_intents SET target=jsonb_set(target,'{fields,email}','\"changed@company.invalid\"') WHERE object_slug='people'")
        elif case == 'changed_record': conn.execute("UPDATE apollo_recipient_controls SET person_record_id='00000000-0000-4000-8000-000000000099'")
        elif case == 'changed_email': conn.execute("UPDATE apollo_recipient_controls SET recipient='changed@company.invalid'")
        elif case == 'source_mismatch': args['source_task_id'] = service.create(owner, title='Other source')['id']
    with pytest.raises((Forbidden, Conflict, ApolloStopError, NotFound)):
        runner.prepare(owner, **args)
    factory.assert_not_called()
    transport.request_json.assert_not_called()


@pytest.mark.parametrize('field,value', [('request_key', ''), ('source_task_id', 'bad'),
    ('person_sync_key', ''), ('contact_id', '../x'), ('subject', 'bad\nsubject'), ('body_html', ''),
    ('reason', ''), ('retry', 1)])
def test_invalid_arguments_before_key_and_http(intake, owner, field, value):
    runner, factory, transport, args = intake
    args[field] = value
    with pytest.raises((InvalidInput, ApolloStopError)):
        runner.prepare(owner, **args)
    factory.assert_not_called()
    transport.request_json.assert_not_called()


def test_non_owner_has_no_key_or_http(intake):
    runner, factory, transport, args = intake
    with pytest.raises(Forbidden): runner.prepare(Actor('other', 'human'), **args)
    factory.assert_not_called()
    transport.request_json.assert_not_called()


@pytest.mark.parametrize('case', ['team', 'user', 'sender', 'malformed_profile', 'contact_id', 'email', 'malformed_contact'])
def test_wrong_provider_context_no_post_and_safe_non_dispatch(intake, owner, case):
    runner, factory, transport, args = intake
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        response = original(method, path, body)
        if path.endswith('api_profile'):
            if case == 'team': response['team_id'] = '9' * 24
            elif case == 'user': response['id'] = '9' * 24
            elif case == 'sender': response['email'] = 'Owner@company.invalid'
            elif case == 'malformed_profile': return ['private payload']
        else:
            if case == 'contact_id': response['contact']['id'] = '9' * 24
            elif case == 'email': response['contact']['email'] = 'Buyer@company.invalid'
            elif case == 'malformed_contact': return {'contact': 'private payload'}
        return response
    transport.request_json.side_effect = request
    result = runner.prepare(owner, **args)
    assert result['status'] == 'not_dispatched' and result['retry_allowed']
    assert runner.prepare(owner, **args) == result
    assert not posts(transport)
    assert factory.call_count == 1
    if case in ('team', 'user', 'sender', 'malformed_profile'):
        assert transport.request_json.call_count == 1


def test_two_workers_create_only_one_provider_draft(intake, owner):
    runner, _, transport, args = intake
    barrier = Barrier(2)
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        if '/contacts/' in path: barrier.wait(timeout=15)
        return original(method, path, body)
    transport.request_json.side_effect = request
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: runner.prepare(owner, **args), range(2)))
    assert any(result['status'] == 'prepared' for result in results)
    assert len(posts(transport)) == 1
    assert runner.prepare(owner, **args)['status'] == 'prepared'


@pytest.mark.parametrize('failure', [TimeoutError('provider-secret'), NotDispatched('provider-secret'),
    {'emailer_message': {'body_html': 'provider-secret'}}, None])
def test_post_failure_or_malformed_response_never_replayed(intake, service, owner, failure):
    runner, _, transport, args = intake
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        if method == 'POST':
            if isinstance(failure, Exception): raise failure
            return failure
        return original(method, path, body)
    transport.request_json.side_effect = request
    result = runner.prepare(owner, **args)
    assert result['status'] == 'uncertain' and not result['retry_allowed']
    assert runner.prepare(owner, **args, retry=True) == result
    assert len(posts(transport)) == 1
    with connect(service.database_url) as conn:
        rows = conn.execute('SELECT details FROM audit_events WHERE kind=%s', (runner.OUTCOME,)).fetchall()
        assert 'provider-secret' not in str(rows) + str(result)


def test_factory_failure_can_only_retry_after_explicit_action(intake, owner):
    runner, factory, transport, args = intake
    factory.side_effect = RuntimeError('private-key-value')
    result = runner.prepare(owner, **args)
    assert result['status'] == 'not_dispatched'
    assert runner.prepare(owner, **args) == result and factory.call_count == 1
    factory.side_effect = None
    assert runner.prepare(owner, **args, retry=True)['status'] == 'prepared'
    assert factory.call_count == 2 and len(posts(transport)) == 1


@pytest.mark.parametrize('phase', ['claim', 'outcome', 'binding'])
def test_lost_audit_or_binding_never_creates_second_draft(intake, owner, phase):
    runner, _, transport, args = intake
    original = TaskService._event
    def event(self, conn, actor, kind, *pos, **kwargs):
        if kind == {'claim': runner.CLAIM, 'outcome': runner.OUTCOME,
                    'binding': 'apollo_review_recipient_bound'}[phase]:
            raise RuntimeError('audit failure')
        return original(self, conn, actor, kind, *pos, **kwargs)
    with patch.object(TaskService, '_event', event):
        if phase == 'binding': assert runner.prepare(owner, **args)['status'] == 'uncertain'
        else:
            with pytest.raises(RuntimeError): runner.prepare(owner, **args)
    assert len(posts(transport)) == (0 if phase == 'claim' else 1)
    if phase != 'claim':
        assert runner.prepare(owner, **args)['status'] in ('attempting', 'uncertain')
        assert len(posts(transport)) == 1


def test_local_email_change_during_get_prevents_post(intake, service, owner):
    runner, _, transport, args = intake
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        result = original(method, path, body)
        if '/contacts/' in path:
            with connect(service.database_url) as conn:
                conn.execute("UPDATE apollo_recipient_controls SET recipient='changed@company.invalid'")
        return result
    transport.request_json.side_effect = request
    with pytest.raises(Forbidden): runner.prepare(owner, **args)
    assert not posts(transport)


def test_changed_request_rejected_before_loading_key_again(intake, owner):
    runner, factory, transport, args = intake
    runner.prepare(owner, **args)
    with pytest.raises(Conflict): runner.prepare(owner, **dict(args, subject='Changed subject'))
    assert factory.call_count == 1 and len(posts(transport)) == 1


@pytest.mark.parametrize('method,path', [('POST', '/api/v1/emailer_messages/x/send_now'),
    ('GET', 'https://evil.invalid'), ('GET', '/api/v1/contacts/' + '9' * 24)])
def test_fixed_host_transport_rejects_unallowlisted_routes(method, path):
    transport = FixedHostOutreachTransport('fake-key', expected_team_id='5' * 24, expected=E, allow_create=True)
    with patch.object(transport._mail, '_request') as request:
        with pytest.raises(ApolloStopError): transport.request_json(method, path)
        request.assert_not_called()


def test_fixed_host_http_only_fake_connection_and_disabled_default():
    transport = FixedHostOutreachTransport('fake-key', expected_team_id='5' * 24, expected=E)
    with patch('buhhu.integrations.apollo_mail_transport.http.client.HTTPSConnection') as connection:
        with pytest.raises(ApolloStopError): transport.request_json('GET', '/api/v1/users/api_profile')
        connection.assert_not_called()
        transport.allow_create = True
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({'contact': {'id': E.contact_id}}).encode()
        transport.request_json('GET', '/api/v1/contacts/' + E.contact_id)
        connection.assert_called_once_with('api.apollo.io', timeout=10)
        assert connection.return_value.request.call_args.args == ('GET', '/api/v1/contacts/' + E.contact_id)
