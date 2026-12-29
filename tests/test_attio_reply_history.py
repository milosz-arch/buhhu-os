from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.attio_reply_history import AttioReplyHistory
from buhhu.core import Actor, Conflict, Forbidden, NotFound, TaskService
from buhhu.db import connect
from buhhu.integrations.attio_notes import NoteReceipt
from test_apollo_reply_takeover import setup_reply

NOTE = '00000000-0000-4000-8000-000000000080'


def ready(service, owner):
    _, transport, ledger, event, preview = setup_reply(service, owner)
    ledger.take_over_reply(owner, event_key=event, expected_fingerprint=preview['fingerprint'],
                          reason='Owner takes conversation\nHistorical decision')
    history = AttioReplyHistory(ledger.policy)
    context = history.context(owner, event_key=event)
    target = context['target']
    writer = Mock()
    writer.append_note.return_value = NoteReceipt(target['workspace_id'], NOTE, target['parent_record_id'])
    return history, event, context, writer, transport


def execute(history, owner, event, context, factory):
    return history.run_once(owner, event_key=event,
        expected_target_sha256=context['target_sha256'], writer_factory=factory)


def test_takeover_receipt_is_appended_once_without_new_send_or_control_change(service, owner):
    history, event, context, writer, transport = ready(service, owner)
    factory = Mock(return_value=writer)
    first = execute(history, owner, event, context, factory)
    second = execute(history, owner, event, context, factory)
    assert first['status'] == second['status'] == 'created'
    assert first['receipt']['note_id'] == NOTE and not first['retry_allowed']
    assert factory.call_count == writer.append_note.call_count == 1
    content = writer.append_note.call_args.kwargs['content']
    assert 'human_owned' in content and 'nie potwierdza' in content
    assert 'conversation\\nHistorical' in content
    transport.send_now.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state'] == 'human_owned'
        assert conn.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n'] == 0


def test_local_preview_does_no_provider_io_and_does_not_claim(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    assert history.context(owner, event_key=event) == context
    assert context['status'] == 'not_recorded'
    writer.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM audit_events WHERE kind LIKE 'attio_reply_note_%'").fetchone()['n'] == 0


@pytest.mark.parametrize('case', ['stale', 'nonowner', 'corrupt_identity', 'corrupt_review'])
def test_invalid_context_rejects_before_writer_factory(service, owner, case):
    history, event, context, writer, _ = ready(service, owner)
    factory = Mock(return_value=writer)
    actor = Actor('intruder', 'human') if case == 'nonowner' else owner
    if case == 'stale': context['target_sha256'] = '0' * 64
    with connect(service.database_url) as conn:
        if case == 'corrupt_identity':
            conn.execute("UPDATE attio_sync_intents SET target_sha256=%s WHERE object_slug='people'", ('0' * 64,))
        if case == 'corrupt_review':
            conn.execute('UPDATE apollo_draft_reviews SET digest=%s', ('0' * 64,))
    with pytest.raises((Forbidden, Conflict)):
        execute(history, actor, event, context, factory)
    factory.assert_not_called()


def test_no_takeover_cannot_create_history(service, owner):
    _, _, ledger, event, _ = setup_reply(service, owner)
    history = AttioReplyHistory(ledger.policy)
    factory = Mock()
    with pytest.raises(NotFound):
        history.run_once(owner, event_key=event, expected_target_sha256='0' * 64, writer_factory=factory)
    factory.assert_not_called()


def test_transport_uncertainty_is_safe_and_never_retried(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    writer.append_note.side_effect = OSError('private-token private-provider-payload')
    factory = Mock(return_value=writer)
    first = execute(history, owner, event, context, factory)
    second = execute(history, owner, event, context, factory)
    assert first['status'] == second['status'] == 'uncertain'
    assert factory.call_count == 1 and not first['retry_allowed']
    with connect(service.database_url) as conn:
        details = conn.execute("SELECT details FROM audit_events WHERE kind='attio_reply_note_outcome'").fetchone()['details']
        assert 'private-' not in str(details)


def test_concurrent_workers_claim_before_network_without_holding_db_lock(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    start = Barrier(2)
    target = context['target']
    def append(**kwargs):
        with connect(service.database_url) as conn:
            conn.execute("SET LOCAL lock_timeout='500ms'")
            conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                ('attio-reply-note:' + target['workspace_id'] + ':' + target['source_event_id'],))
        return NoteReceipt(target['workspace_id'], NOTE, target['parent_record_id'])
    writer.append_note.side_effect = append
    factory = Mock(return_value=writer)
    def worker():
        start.wait(timeout=10)
        return execute(history, owner, event, context, factory)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: worker(), range(2)))
    assert factory.call_count == writer.append_note.call_count == 1
    assert all(r['status'] in ('attempting', 'created') for r in results)
    assert history.context(owner, event_key=event)['status'] == 'created'


@pytest.mark.parametrize('fail_kind', ['attio_reply_note_claimed', 'attio_reply_note_outcome'])
def test_audit_failure_before_or_after_network_never_duplicates_note(service, owner, fail_kind):
    history, event, context, writer, _ = ready(service, owner)
    factory = Mock(return_value=writer)
    original = TaskService._event
    def fail(self, conn, actor, kind, *args, **kwargs):
        if kind == fail_kind: raise RuntimeError('Audit unavailable')
        return original(self, conn, actor, kind, *args, **kwargs)
    with patch.object(TaskService, '_event', fail):
        with pytest.raises(RuntimeError): execute(history, owner, event, context, factory)
    if fail_kind == 'attio_reply_note_claimed':
        factory.assert_not_called()
        assert history.context(owner, event_key=event)['status'] == 'not_recorded'
    else:
        assert history.context(owner, event_key=event)['status'] == 'attempting'
        assert execute(history, owner, event, context, factory)['status'] == 'attempting'
        assert factory.call_count == 1


def test_later_resume_does_not_rewrite_historical_decision_or_duplicate_note(service, owner):
    history, event, context, writer, _ = ready(service, owner)
    factory = Mock(return_value=writer)
    execute(history, owner, event, context, factory)
    history.policy.set_state(owner, 'req-person-1',
        state='active', reason='Owner resumes')
    assert execute(history, owner, event, context, factory)['status'] == 'created'
    assert factory.call_count == 1


@pytest.mark.parametrize('failure', [False, True])
def test_runtime_takeover_automatically_appends_history_without_extra_approval(service, owner, failure):
    from buhhu.bd.apollo_runtime import ApolloRuntime
    from test_apollo_recipient_policy import E, WORKSPACE_ID
    _, transport, _, event, preview = setup_reply(service, owner)
    runtime = ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24,
        attio_workspace_id=WORKSPACE_ID, attio_workspace_slug='fictional')
    writer = Mock()
    factory = Mock()
    def make(target):
        if failure: raise OSError('private-credential-error')
        writer.append_note.return_value = NoteReceipt(target['workspace_id'], NOTE, target['parent_record_id'])
        return writer
    factory.side_effect = make
    with patch.object(runtime, '_attio_history_writer', factory):
        result = runtime.take_over_reply(owner, event_key=event,
            expected_fingerprint=preview['fingerprint'], reason='Owner takes conversation')
        replay = runtime.take_over_reply(owner, event_key=event,
            expected_fingerprint=preview['fingerprint'], reason='Idempotent replay')
        display = runtime.reply_preview(owner, event_key=event)
    assert result['recorded'] and replay['already_recorded']
    status = 'not_dispatched' if failure else 'created'
    assert result['crm_history']['status'] == replay['crm_history']['status'] == status
    assert display['crm_history']['status'] == status
    assert factory.call_count == 1
    transport.send_now.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state'] == 'human_owned'
