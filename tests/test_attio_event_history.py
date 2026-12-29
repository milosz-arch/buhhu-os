"""Send/finish audit events → append-only Attio notes. PostgreSQL; every provider is fake."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.attio_event_history import AttioEventHistory
from buhhu.core import Actor, Forbidden, TaskService
from buhhu.db import connect
from buhhu.integrations.apollo_sequence_stop import ApolloSequenceStop
from buhhu.integrations.attio_notes import NoteReceipt
from test_apollo_recipient_policy import context as send_context, send, E, WORKSPACE_ID

NOTE = '00000000-0000-4000-8000-000000000090'


def writer_factory():
    writer = Mock()
    def make(target):
        writer.append_note.return_value = NoteReceipt(target['workspace_id'], NOTE, target['parent_record_id'])
        return writer
    return Mock(side_effect=make), writer


def sent_and_completed(service, owner):
    saved, transport, runner, policy = send_context(service, owner)
    assert send(saved, runner, owner)['status'] == 'accepted'
    assert runner.observe(owner, saved['review_id'])['status'] == 'completed'
    return saved, transport, AttioEventHistory(policy)


def test_send_events_become_one_note_each_without_provider_or_state_change(service, owner):
    saved, transport, history = sent_and_completed(service, owner)
    factory, writer = writer_factory()
    events = history.source_events(owner, review_id=saved['review_id'])
    assert len(events) == 2
    first = history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    second = history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    assert [r['status'] for r in first] == [r['status'] for r in second] == ['created', 'created']
    assert writer.append_note.call_count == 2
    contents = [call.kwargs['content'] for call in writer.append_note.call_args_list]
    assert 'przyjęło jedno żądanie wysyłki' in contents[0] and 'nie potwierdza dostarczenia' in contents[0]
    assert 'status completed' in contents[1] and 'nie potwierdza dostarczenia' in contents[1]
    assert all(saved['review_id'] in c and '4' * 24 in c for c in contents)
    transport.send_now.assert_called_once()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT status FROM apollo_send_attempts').fetchone()['status'] == 'completed'


def test_local_context_does_not_claim_or_call_writer(service, owner):
    saved, _, history = sent_and_completed(service, owner)
    event = history.source_events(owner, review_id=saved['review_id'])[0]
    assert history.context(owner, source_event_id=event)['status'] == 'not_recorded'
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM audit_events WHERE kind LIKE 'attio_event_note_%'").fetchone()['n'] == 0


def test_send_without_pre_send_binding_never_gets_crm_history(service, owner):
    from test_apollo_send_attempts import setup
    from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
    saved, _, runner = setup(service, owner)
    assert runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])['status'] == 'accepted'
    history = AttioEventHistory(ApolloRecipientPolicy(service, workspace_id=WORKSPACE_ID))
    factory, writer = writer_factory()
    result = history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    assert [r['status'] for r in result] == ['not_applicable']
    factory.assert_not_called()


def test_non_owner_and_stale_target_are_rejected_before_writer(service, owner):
    saved, _, history = sent_and_completed(service, owner)
    event = history.source_events(owner, review_id=saved['review_id'])[0]
    factory, _ = writer_factory()
    with pytest.raises(Forbidden):
        history.context(Actor('intruder', 'human'), source_event_id=event)
    from buhhu.core import Conflict
    with pytest.raises(Conflict):
        history.run_once(owner, source_event_id=event, expected_target_sha256='0' * 64, writer_factory=factory)
    factory.assert_not_called()


def test_writer_setup_failure_is_not_dispatched_never_auto_retried_and_keeps_send_state(service, owner):
    saved, _, history = sent_and_completed(service, owner)
    factory = Mock(side_effect=OSError('private-token private-payload'))
    first = history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    second = history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    assert [r['status'] for r in first] == [r['status'] for r in second] == ['not_dispatched', 'not_dispatched']
    assert factory.call_count == 2  # once per event, not again on the second pass
    with connect(service.database_url) as conn:
        details = conn.execute("SELECT string_agg(details::text,' ') AS d FROM audit_events WHERE kind='attio_event_note_outcome'").fetchone()['d']
        assert 'private-' not in details
        assert conn.execute('SELECT status FROM apollo_send_attempts').fetchone()['status'] == 'completed'


def test_concurrent_workers_write_each_event_once(service, owner):
    saved, _, history = sent_and_completed(service, owner)
    factory, writer = writer_factory()
    start = Barrier(2)
    def worker(_):
        start.wait(timeout=10)
        return history.record_all(owner, writer_factory=factory, review_id=saved['review_id'])
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, range(2)))
    assert writer.append_note.call_count == 2
    assert {history.context(owner, source_event_id=e)['status']
            for e in history.source_events(owner, review_id=saved['review_id'])} == {'created'}


@pytest.mark.parametrize('fail_kind', ['attio_event_note_claimed', 'attio_event_note_outcome'])
def test_audit_failure_before_or_after_network_never_duplicates(service, owner, fail_kind):
    saved, _, history = sent_and_completed(service, owner)
    event = history.source_events(owner, review_id=saved['review_id'])[0]
    ctx = history.context(owner, source_event_id=event)
    factory, writer = writer_factory()
    original = TaskService._event
    def fail(self, conn, actor, kind, *args, **kwargs):
        if kind == fail_kind: raise RuntimeError('Audit unavailable')
        return original(self, conn, actor, kind, *args, **kwargs)
    with patch.object(TaskService, '_event', fail):
        with pytest.raises(RuntimeError):
            history.run_once(owner, source_event_id=event, expected_target_sha256=ctx['target_sha256'], writer_factory=factory)
    expected = 'not_recorded' if fail_kind == 'attio_event_note_claimed' else 'attempting'
    assert history.context(owner, source_event_id=event)['status'] == expected
    history.run_once(owner, source_event_id=event, expected_target_sha256=ctx['target_sha256'], writer_factory=factory)
    assert writer.append_note.call_count == 1


def finish_runtime(service, owner):
    from test_apollo_reply_takeover import setup_reply
    saved, _, ledger, event, preview = setup_reply(service, owner)
    ledger.take_over_reply(owner, event_key=event, expected_fingerprint=preview['fingerprint'], reason='Owner takeover fixture')
    runtime = ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24,
        attio_workspace_id=WORKSPACE_ID, attio_workspace_slug='fictional')
    return runtime, event, preview


@pytest.mark.parametrize('state', ['finished', 'active', 'unknown'])
def test_runtime_finish_request_and_conclusive_readback_are_appended(service, owner, state):
    from test_apollo_finish_runtime import reply_http, SEQ
    runtime, event, preview = finish_runtime(service, owner)
    calls, http = reply_http()
    def http_state(self, method, path, body=None):
        value = http(self, method, path, body)
        if path.startswith('/api/v1/contacts/') and calls.count((method, path)) > 2:
            if state == 'unknown': return dict(contact=dict(id=E.contact_id, email=E.recipient))
            value['contact']['contact_campaign_statuses'][0]['status'] = state
        return value
    factory, writer = writer_factory()
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), \
            patch.object(ApolloSequenceStop, '_request', http_state), \
            patch.object(runtime, '_attio_history_writer', factory):
        intent = runtime.prepare_reply_finish(owner, event_key=event, expected_fingerprint=preview['fingerprint'],
            sequence_id=SEQ, reason='Owner selected this verified sequence')
        ctx = runtime.finish_context(owner, intent['request_key'])
        requested = runtime.execute_finish(owner, intent['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
        observed = runtime.execute_finish(owner, intent['request_key'], expected_target_sha256=ctx['target_sha256'], operation='observe')
    assert requested['status'] == 'requested' and [r['status'] for r in requested['crm_history']] == ['created']
    expected_read = ['created', 'created'] if state != 'unknown' else ['created', 'not_applicable']
    assert [r['status'] for r in observed['crm_history']] == expected_read
    assert len([c for c in calls if c[0] == 'POST']) == 1
    contents = [call.kwargs['content'] for call in writer.append_note.call_args_list]
    assert 'nie potwierdza zatrzymania' in contents[0] and SEQ in contents[0]
    if state == 'finished':
        assert 'finished' in contents[1] and 'nie jest globalnym zatrzymaniem' in contents[1]
    if state == 'active':
        assert 'nadal aktywny' in contents[1]
    assert len(contents) == (2 if state != 'unknown' else 1)
    assert observed['stop_confirmed'] is False


def test_runtime_crm_outage_never_changes_finish_or_retries_provider(service, owner):
    from test_apollo_finish_runtime import reply_http, SEQ
    runtime, event, preview = finish_runtime(service, owner)
    calls, http = reply_http()
    factory = Mock(side_effect=OSError('private-credential-error'))
    with patch('buhhu.bd.apollo_runtime.load_saved_key', return_value='fake'), \
            patch.object(ApolloSequenceStop, '_request', http), \
            patch.object(runtime, '_attio_history_writer', factory):
        intent = runtime.prepare_reply_finish(owner, event_key=event, expected_fingerprint=preview['fingerprint'],
            sequence_id=SEQ, reason='Owner selected this verified sequence')
        ctx = runtime.finish_context(owner, intent['request_key'])
        result = runtime.execute_finish(owner, intent['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
        replay = runtime.execute_finish(owner, intent['request_key'], expected_target_sha256=ctx['target_sha256'], operation='finish_once')
    assert result['status'] == 'requested' and result['crm_history'][0]['status'] == 'not_dispatched'
    assert replay['status'] == 'requested' and 'crm_history' not in replay
    assert factory.call_count == 1 and len([c for c in calls if c[0] == 'POST']) == 1
    with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('Local only')):
        assert [i['status'] for i in runtime.event_history(owner, request_key=intent['request_key'])] == ['not_dispatched']
