"""Audit P1-1: failure before the mutating request is proven harmless; after it, never retried.

PostgreSQL with fake providers. A retry is always an explicit owner action.
"""
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.core import Actor, Forbidden
from buhhu.db import connect
from buhhu.integrations.apollo_mail_transport import ApolloMailTransport
from buhhu.integrations.apollo_sequence_stop import ApolloSequenceStop, ApolloStopError, NotDispatched
from buhhu.integrations.attio_notes import AttioNotes, NoteNotDispatched, NoteReceipt
from buhhu.integrations.attio_records import AttioRecordError
from test_apollo_draft_check import E
from test_apollo_finish_intents import prepare, TEAM, SEQ, CONTACT
from test_apollo_finish_runtime import http_calls
from test_apollo_recipient_policy import WORKSPACE_ID, OBJECT_IDS
from test_apollo_send_attempts import setup
from test_attio_reply_history import ready, execute, NOTE

SEQUENCE_ARGS = dict(sequence_id=SEQ, contact_id=CONTACT, expected_contact_email='buyer@company.invalid')


def finish_runtime(service):
    return ApolloRuntime(service, expected_email='owner@company.invalid', team_id=TEAM)


def audit_count(service, kind):
    with connect(service.database_url) as conn:
        return conn.execute('SELECT count(*) AS n FROM audit_events WHERE kind=%s', (kind,)).fetchone()['n']


@pytest.mark.parametrize('failure', [ApolloStopError('rate_limited'), OSError('PRIVATE payload')])
def test_transport_read_failure_is_not_dispatched_and_sends_no_post(failure):
    stop = ApolloSequenceStop('fake-key', expected_account_email='owner@company.invalid',
                              expected_team_id=TEAM, allow_requests=True)
    with patch.object(ApolloSequenceStop, '_request', side_effect=failure) as wire:
        with pytest.raises(NotDispatched) as error:
            stop.request_finish(**SEQUENCE_ARGS)
    assert 'PRIVATE' not in str(error.value)
    assert all(call.args[0] == 'GET' for call in wire.call_args_list)


def test_finish_read_failure_returns_to_prepared_then_owner_click_succeeds(service, owner):
    row = prepare(service, owner)
    r = finish_runtime(service)
    ctx = r.finish_context(owner, row['request_key'])
    def execute_finish():
        return r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), \
            patch.object(ApolloSequenceStop, '_request', side_effect=ApolloStopError('rate_limited')):
        first = execute_finish()
    assert first['status'] == 'prepared' and first['not_dispatched_code'] == 'rate_limited'
    assert not first['stop_confirmed']
    after = r.finish_context(owner, row['request_key'])
    assert after['can_request'] and after['not_dispatched_code'] == 'rate_limited'
    assert service.get(row['task_id'])['status'] != 'waiting'
    assert audit_count(service, 'apollo_finish_not_dispatched') == 1

    calls, http = http_calls()
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), patch.object(ApolloSequenceStop, '_request', http):
        second = execute_finish()
        third = execute_finish()
    assert second['status'] == third['status'] == 'requested'
    assert len([c for c in calls if c[0] == 'POST']) == 1
    assert r.finish_context(owner, row['request_key'])['not_dispatched_code'] is None


def test_finish_failure_during_post_stays_uncertain_with_no_way_back(service, owner):
    row = prepare(service, owner)
    r = finish_runtime(service)
    ctx = r.finish_context(owner, row['request_key'])
    _, reads = http_calls()
    def post_fails(self, method, path, body=None):
        if method == 'POST':
            raise ApolloStopError('connection_failed')
        return reads(self, method, path, body)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), patch.object(ApolloSequenceStop, '_request', post_fails):
        first = r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    assert first['status'] == 'uncertain'
    assert not r.finish_context(owner, row['request_key'])['can_request']
    assert audit_count(service, 'apollo_finish_not_dispatched') == 0


def contact_response(*, status='finished', contact_id=CONTACT, email='buyer@company.invalid', sequence=SEQ, record='a' * 24):
    return dict(contacts=[dict(id=contact_id, email=email, contact_campaign_statuses=[
        dict(id=record, emailer_campaign_id=sequence, status=status)])], num_contacts=1)


def documented_http(response):
    calls, reads = http_calls()
    def http(self, method, path, body=None):
        if method == 'POST':
            calls.append((method, path))
            return response
        return reads(self, method, path, body)
    return calls, http


def test_documented_synchronous_response_is_a_request_receipt_not_a_stop_claim(service, owner):
    row = prepare(service, owner)
    r = finish_runtime(service)
    ctx = r.finish_context(owner, row['request_key'])
    calls, http = documented_http(contact_response())
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), patch.object(ApolloSequenceStop, '_request', http):
        first = r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
        replay = r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    assert first['status'] == replay['status'] == 'requested' and first['job_id'] == 'a' * 24
    assert first['stop_confirmed'] is False
    assert len([c for c in calls if c[0] == 'POST']) == 1


@pytest.mark.parametrize('response', [
    contact_response(status='active'),
    contact_response(contact_id='9' * 24),
    contact_response(email='other@company.invalid'),
    contact_response(sequence='9' * 24),
    contact_response(record='not-an-id'),
    dict(contacts=[]),
    dict(contacts=contact_response()['contacts'] * 2),
    dict(),
])
def test_unconfirmed_synchronous_response_stays_uncertain_with_a_safe_reason(service, owner, response):
    row = prepare(service, owner)
    r = finish_runtime(service)
    ctx = r.finish_context(owner, row['request_key'])
    _, http = documented_http(response)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), patch.object(ApolloSequenceStop, '_request', http):
        first = r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    assert first['status'] == 'uncertain' and first['job_id'] is None
    after = r.finish_context(owner, row['request_key'])
    assert after['uncertain_code'] == 'unverified_receipt' and not after['can_request']


def test_provider_refusal_reason_is_visible_without_provider_text(service, owner):
    row = prepare(service, owner)
    r = finish_runtime(service)
    ctx = r.finish_context(owner, row['request_key'])
    _, reads = http_calls()
    def refused(self, method, path, body=None):
        if method == 'POST':
            raise ApolloStopError('forbidden')
        return reads(self, method, path, body)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), patch.object(ApolloSequenceStop, '_request', refused):
        r.execute_finish(owner, row['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    assert r.finish_context(owner, row['request_key'])['uncertain_code'] == 'forbidden'


def test_interrupted_hold_is_not_undone_by_a_late_non_dispatch(service, owner):
    row = prepare(service, owner)
    runner = ApolloFinishIntents(service)
    with connect(service.database_url) as conn:
        conn.execute("UPDATE apollo_finish_intents SET status='uncertain',attempt_token=gen_random_uuid() WHERE request_key=%s", (row['request_key'],))
        token = conn.execute('SELECT attempt_token FROM apollo_finish_intents WHERE request_key=%s', (row['request_key'],)).fetchone()['attempt_token']
    assert runner._release_not_dispatched(owner, row['request_key'], token, 'rate_limited')['status'] == 'uncertain'


def test_send_recheck_failure_makes_no_post_and_is_held_without_retry(service, owner):
    transport = ApolloMailTransport('fake-key', expected_team_id='5' * 24, expected=E, allow_send=True)
    with patch.object(transport, '_request', side_effect=ApolloStopError('rate_limited')) as wire:
        with pytest.raises(NotDispatched):
            transport.send_now('4' * 24)
    assert all(call.args[0] == 'GET' for call in wire.call_args_list)

    saved, mock_transport, runner = setup(service, owner)
    mock_transport.send_now.side_effect = NotDispatched('rate_limited')
    assert runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])['status'] == 'held'
    assert runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])['status'] == 'held'
    mock_transport.send_now.assert_called_once()


def notes():
    return AttioNotes('fictional-token', workspace_slug='fictional', workspace_id=WORKSPACE_ID,
                      object_ids=OBJECT_IDS, allow_writes=True)


def test_note_read_failure_is_not_dispatched_but_post_failure_is_uncertain():
    args = dict(parent_record_id='00000000-0000-4000-8000-000000000081', expected_email='a@company.invalid', title='T', content='C')
    client = notes()
    with patch.object(client._records, '_request', side_effect=AttioRecordError('rate_limited')) as wire:
        with pytest.raises(NoteNotDispatched):
            client.append_note(**args)
    wire.assert_called_once()
    with patch.object(client, '_verify_parent'), \
            patch.object(client._records, '_request', side_effect=AttioRecordError('transport_failed', uncertain=True)):
        with pytest.raises(AttioRecordError) as error:
            client.append_note(**args)
    assert not isinstance(error.value, NoteNotDispatched) and error.value.uncertain


def test_note_retry_needs_explicit_owner_action_and_writes_once(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    broken = Mock(side_effect=OSError('private-credential-error'))
    assert execute(history, owner, event, context, broken)['status'] == 'not_dispatched'
    replay = execute(history, owner, event, context, broken)
    assert replay['status'] == 'not_dispatched' and replay['retry_allowed']
    broken.assert_called_once()

    factory = Mock(return_value=writer)
    def retry():
        return history.run_once(owner, event_key=event, expected_target_sha256=context['target_sha256'],
                                writer_factory=factory, retry=True)
    created = retry()
    assert created['status'] == 'created' and created['receipt']['note_id'] == NOTE and not created['retry_allowed']
    assert retry()['status'] == 'created'
    assert writer.append_note.call_count == 1


def test_uncertain_note_is_never_written_again_even_with_retry(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    writer.append_note.side_effect = OSError('private-provider-payload')
    factory = Mock(return_value=writer)
    assert execute(history, owner, event, context, factory)['status'] == 'uncertain'
    again = history.run_once(owner, event_key=event, expected_target_sha256=context['target_sha256'],
                             writer_factory=factory, retry=True)
    assert again['status'] == 'uncertain' and not again['retry_allowed']
    assert writer.append_note.call_count == 1


def crm_runtime(service):
    return ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24,
                         attio_workspace_id=WORKSPACE_ID, attio_workspace_slug='fictional')


def test_panel_lists_and_retries_only_safe_notes(service, owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running, request, bootstrap
    history, event, context, writer, _ = ready(service, owner)
    assert execute(history, owner, event, context, Mock(side_effect=OSError('private')))['status'] == 'not_dispatched'
    runtime = crm_runtime(service)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('Local only')):
        items = runtime.crm_history_items(owner)['items']
    item = next(i for i in items if i['kind'] == 'reply')
    assert item['status'] == 'not_dispatched' and item['can_write']
    with pytest.raises(Forbidden):
        runtime.crm_history_items(Actor('intruder', 'human'))

    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=runtime)
    form = dict(csrf=server.csrf_token, kind='reply', source=event, expected_target_sha256=item['target_sha256'])
    factory = Mock(return_value=writer)
    with running(server), patch.object(runtime, '_attio_history_writer', factory):
        assert request(server, path='/apollo-crm-history')[0] == 403
        cookie = bootstrap(server)
        status, _, page = request(server, path='/apollo-crm-history', cookie=cookie)
        assert status == 200 and 'action="/apollo-crm-history"' in page
        factory.assert_not_called()
        assert request(server, 'POST', '/apollo-crm-history', data=form, cookie=cookie)[0] == 403
        assert request(server, 'POST', '/apollo-crm-history', data=dict(form, csrf='wrong'), cookie=cookie, origin=server.origin)[0] == 403
        assert request(server, 'POST', '/apollo-crm-history', data=dict(form, kind='other'), cookie=cookie, origin=server.origin)[0] == 400
        factory.assert_not_called()
        assert request(server, 'POST', '/apollo-crm-history', data=form, cookie=cookie, origin=server.origin)[0] == 303
        assert request(server, 'POST', '/apollo-crm-history', data=form, cookie=cookie, origin=server.origin)[0] == 303
    assert writer.append_note.call_count == 1
    assert history.context(owner, event_key=event)['status'] == 'created'


def test_uncertain_note_is_listed_without_a_write_button(service, owner):
    from buhhu.bd.review_server import render_crm_history
    history, event, context, writer, _ = ready(service, owner)
    writer.append_note.side_effect = OSError('private')
    execute(history, owner, event, context, Mock(return_value=writer))
    listing = crm_runtime(service).crm_history_items(owner)
    item = next(i for i in listing['items'] if i['kind'] == 'reply')
    assert item['status'] == 'uncertain' and not item['can_write']
    page = render_crm_history(dict(configured=True, items=[item]), 'csrf')
    assert 'Sprawdź w Attio' in page and '<form' not in page
