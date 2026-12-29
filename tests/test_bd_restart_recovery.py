"""Restart/fault acceptance on isolated PostgreSQL and fake providers only.

Fresh service objects simulate restart; SystemExit simulates loss of a worker.
No OS process is killed. Inbound has an atomic DB transaction, not an external
mutation claim: both rollback and lost acknowledgement after commit are tested.
"""
from unittest.mock import Mock, patch

import pytest

from buhhu.core import Forbidden, TaskService
from buhhu.db import connect
from buhhu.bd.apollo_outreach_intake import ApolloOutreachIntake
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.attio_reply_history import AttioReplyHistory
from buhhu.bd.attio_event_history import AttioEventHistory
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.bd.inbound_store import InboundStore
from buhhu.integrations.gmail_oauth import GmailOAuthError
from buhhu.integrations.gmail_reader import GmailReadError
from test_apollo_outreach_intake import intake, posts
from test_apollo_send_attempts import setup as send_setup
from test_apollo_finish_intents import prepare as finish_prepare, transport as finish_transport
from test_attio_sync_intents import fake_client, prepare_company
from test_attio_reply_history import ready as reply_note_ready
from test_attio_event_history import sent_and_completed, writer_factory
from test_apollo_review_identity import fixture as identity_ready, record, inbound
from test_apollo_recipient_policy import E, WORKSPACE_ID, context as recipient_context
from test_inbound_store import response, counts


PHASES = ['before_http', 'lost_ack', 'timeout']


@pytest.fixture(autouse=True)
def forbid_live_provider_network():
    with patch('http.client.HTTPSConnection', side_effect=AssertionError('Live HTTP forbidden')) as http:
        yield
        http.assert_not_called()


def fresh(service):
    return TaskService(service.database_url, service.owner_id)


def fault(phase):
    return TimeoutError('fictional request timeout') if phase == 'timeout' else SystemExit('simulated worker loss')


def invoke(call, phase):
    if phase == 'timeout':
        return call()
    with pytest.raises(SystemExit):
        call()


def restarted_intake(service, factory):
    return ApolloOutreachIntake(ApolloRecipientPolicy(fresh(service), workspace_id=WORKSPACE_ID),
        team_id='5' * 24, user_id=E.user_id, email_account_id=E.email_account_id,
        sender=E.sender, transport_factory=factory)


@pytest.mark.parametrize('phase', PHASES)
def test_draft_restart_preserves_claim_and_never_creates_second_draft(intake, service, owner, phase):
    runner, factory, transport, args = intake
    original = transport.request_json.side_effect
    def request(method, path, body=None):
        if method == 'POST':
            with connect(service.database_url) as conn:
                assert conn.execute('SELECT count(*) AS n FROM audit_events WHERE kind=%s',
                    (runner.CLAIM,)).fetchone()['n'] == 1
            raise fault(phase)
        return original(method, path, body)
    transport.request_json.side_effect = request
    if phase == 'before_http':
        claim = ApolloOutreachIntake._claim
        def crash_after_claim(self, *a, **kw):
            result = claim(self, *a, **kw)
            assert result[0] is not None
            raise fault(phase)
        with patch.object(ApolloOutreachIntake, '_claim', crash_after_claim):
            invoke(lambda: runner.prepare(owner, **args), phase)
    else:
        invoke(lambda: runner.prepare(owner, **args), phase)
    previous_calls = list(transport.mock_calls)
    previous_factory_calls = list(factory.mock_calls)
    resumed = restarted_intake(service, factory)
    status = 'uncertain' if phase == 'timeout' else 'attempting'
    for _ in range(2):
        result = resumed.prepare(owner, **args)
        assert result['status'] == status and result['retry_allowed'] is False
    assert transport.mock_calls == previous_calls and factory.mock_calls == previous_factory_calls
    assert len(posts(transport)) == (0 if phase == 'before_http' else 1)


@pytest.mark.parametrize('phase', PHASES)
def test_send_restart_never_repeats_mutation(service, owner, phase):
    saved, transport, runner = send_setup(service, owner)
    def crash_or_timeout(*args):
        assert ApolloSendAttempts(fresh(service)).get(owner, saved['review_id'])['status'] == 'attempting'
        raise fault(phase)
    if phase == 'before_http': transport.read_draft.side_effect = crash_or_timeout
    else: transport.send_now.side_effect = crash_or_timeout
    invoke(lambda: runner.run_once(owner, saved['review_id'], expected_digest=saved['digest']), phase)
    calls = list(transport.mock_calls)
    resumed = ApolloSendAttempts(fresh(service), transport=transport, enabled=True)
    for _ in range(2):
        result = resumed.run_once(owner, saved['review_id'], expected_digest=saved['digest'])
        assert result['status'] == ('uncertain' if phase == 'timeout' else 'attempting')
        assert not result['retry_allowed']
    assert transport.mock_calls == calls
    assert transport.send_now.call_count == (0 if phase == 'before_http' else 1)


@pytest.mark.parametrize('phase', PHASES)
def test_finish_restart_keeps_unknown_outcome_without_resubmission(service, owner, phase):
    row = finish_prepare(service, owner)
    transport = finish_transport()
    mutations = []
    def request(**kwargs):
        assert ApolloFinishIntents(fresh(service)).get(owner, row['request_key'])['status'] == 'attempting'
        if phase != 'before_http': mutations.append(kwargs)
        raise fault(phase)
    transport.request_finish.side_effect = request
    invoke(lambda: ApolloFinishIntents(service, transport=transport, enabled=True).run_once(owner, row['request_key']), phase)
    resumed = ApolloFinishIntents(fresh(service), transport=transport, enabled=True)
    for _ in range(2):
        result = resumed.run_once(owner, row['request_key'])
        assert result['status'] == ('uncertain' if phase == 'timeout' else 'attempting')
        assert not result['stop_confirmed'] and not result['retry_allowed']
    transport.request_finish.assert_called_once()
    assert len(mutations) == (0 if phase == 'before_http' else 1)


@pytest.mark.parametrize('phase', PHASES)
@pytest.mark.parametrize('ledger_kind', ['reply', 'event'])
def test_note_restart_for_both_ledgers_never_appends_twice(service, owner, phase, ledger_kind):
    if ledger_kind == 'reply':
        history, event, context, writer, _ = reply_note_ready(service, owner)
        source = dict(event_key=event)
    else:
        saved, _, history = sent_and_completed(service, owner)
        event = history.source_events(owner, review_id=saved['review_id'])[0]
        source = dict(source_event_id=event)
        context = history.context(owner, **source)
        _, writer = writer_factory()
    factory = Mock(return_value=writer)
    if phase == 'before_http': factory.side_effect = fault(phase)
    else: writer.append_note.side_effect = fault(phase)
    def run(ledger):
        return ledger.run_once(owner, **source, expected_target_sha256=context['target_sha256'], writer_factory=factory)
    invoke(lambda: run(history), phase)
    resumed = type(history)(ApolloRecipientPolicy(fresh(service), workspace_id=WORKSPACE_ID))
    factory_calls, writer_calls = list(factory.mock_calls), list(writer.mock_calls)
    for _ in range(2):
        result = run(resumed)
        assert result['status'] == ('uncertain' if phase == 'timeout' else 'attempting')
        assert not result['retry_allowed']
    assert factory.mock_calls == factory_calls and writer.mock_calls == writer_calls
    assert writer.append_note.call_count == (0 if phase == 'before_http' else 1)


@pytest.mark.parametrize('phase', PHASES)
def test_attio_record_sync_restart_never_creates_twice(service, owner, phase):
    client = fake_client()
    row = prepare_company(service, owner, client=client)
    def fail(*args, **kwargs):
        assert AttioSyncIntents(fresh(service)).get(owner, row['request_key'])['status'] == 'attempting'
        raise fault(phase)
    if phase == 'before_http': client.find_company.side_effect = fail
    else: client.create_company.side_effect = fail
    invoke(lambda: AttioSyncIntents(service, client=client, enabled=True).run_once(owner, row['request_key']), phase)
    calls = list(client.mock_calls)
    resumed = AttioSyncIntents(fresh(service), client=client, enabled=True)
    for _ in range(2):
        result = resumed.run_once(owner, row['request_key'])
        assert result['status'] == ('uncertain' if phase == 'timeout' else 'attempting')
        assert result['retry_allowed'] is False
    assert client.mock_calls == calls
    assert client.create_company.call_count == (0 if phase == 'before_http' else 1)


@pytest.mark.parametrize('error', [SystemExit, TimeoutError])
@pytest.mark.parametrize('boundary', ['before_commit', 'lost_ack_after_commit'])
def test_inbound_atomic_save_and_lost_ack_are_replay_safe(service, owner, error, boundary):
    batch = [response()]
    original = TaskService._event
    def fail_before_commit(self, conn, actor, kind, *args, **kwargs):
        original(self, conn, actor, kind, *args, **kwargs)
        if kind == 'inbound_staged':
            assert conn.execute('SELECT count(*) AS n FROM inbound_messages').fetchone()['n'] == 1
            raise error('simulated interruption')
    store = InboundStore(service)
    ingest = InboundStore.ingest_gmail_batch
    def lose_ack(self, *args, **kwargs):
        ingest(self, *args, **kwargs)
        raise error('lost DB acknowledgement')
    with patch.object(TaskService, '_event', fail_before_commit) if boundary == 'before_commit' else \
            patch.object(InboundStore, 'ingest_gmail_batch', lose_ack):
        with pytest.raises(error):
            store.ingest_gmail_batch(owner, mailbox_id='mailbox-fixture', responses=batch)
    resumed = InboundStore(fresh(service))
    before = counts(service)
    assert before[0] == (0 if boundary == 'before_commit' else 1)
    # Constructing a fresh service does not run pending work.
    assert counts(service) == before
    receipt = resumed.ingest_gmail_batch(owner, mailbox_id='mailbox-fixture', responses=batch)
    after = counts(service)
    assert after[0] == after[2] == 1
    if boundary == 'lost_ack_after_commit':
        assert not receipt.inserted_keys and len(receipt.duplicate_keys) == 1 and after == before
    else:
        assert len(receipt.inserted_keys) == 1
    again = InboundStore(fresh(service)).ingest_gmail_batch(owner, mailbox_id='mailbox-fixture', responses=batch)
    assert not again.inserted_keys and counts(service) == after


def test_lost_apollo_api_key_blocks_before_send_claim_or_http(service, owner):
    saved, transport, _, _ = recipient_context(service, owner)
    resumed = ApolloRuntime(fresh(service), expected_email=E.sender, team_id='5' * 24,
                            attio_workspace_id=WORKSPACE_ID)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=Forbidden('Credential unavailable')), \
            patch('buhhu.bd.apollo_runtime.ApolloMailTransport') as provider:
        with pytest.raises(Forbidden):
            resumed.run_once(owner, saved['review_id'], expected_digest=saved['digest'])
        provider.assert_not_called()
    transport.send_now.assert_not_called()
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n'] == 0


def test_lost_draft_key_records_non_dispatch_without_automatic_retry(intake, service, owner):
    runner, factory, transport, args = intake
    factory.side_effect = Forbidden('Credential unavailable')
    assert runner.prepare(owner, **args)['status'] == 'not_dispatched'
    result = restarted_intake(service, factory).prepare(owner, **args)
    assert result['status'] == 'not_dispatched' and result['retry_allowed'] is True
    factory.assert_called_once()
    assert not posts(transport)


@pytest.mark.parametrize('failure', ['expired_refresh', 'unauthorized_mailbox'])
def test_expired_gmail_oauth_never_loses_already_saved_message(service, owner, failure):
    saved, _, store = identity_ready(service, owner)
    record(store, owner, saved)
    event = inbound(service, owner)
    with connect(service.database_url) as conn:
        before = conn.execute('SELECT event_key,task_id,raw_sha256,raw_message FROM inbound_messages').fetchall()
    credentials = Mock(token='fictional-expired-token')
    reader = Mock()
    reader.verify_mailbox_exact.side_effect = GmailReadError('unauthorized')
    with patch('buhhu.integrations.gmail_oauth.load_gmail_credentials',
               **({'side_effect': GmailOAuthError('refresh_failed')} if failure == 'expired_refresh'
                  else {'return_value': credentials})), \
            patch('buhhu.integrations.gmail_reader.GmailReader', return_value=reader), \
            patch('buhhu.bd.apollo_runtime.load_saved_key', side_effect=AssertionError('No Apollo reads')):
        runtime = ApolloRuntime(fresh(service), expected_email=E.sender, team_id='5' * 24,
                                attio_workspace_id=WORKSPACE_ID)
        with pytest.raises((GmailOAuthError, GmailReadError)): runtime.read_known_threads(owner)
        assert [r['event_key'] for r in runtime.reply_inbox(owner)['items']] == [event]
        assert runtime.reply_preview(owner, event_key=event)['proposal']['route']['status'] == 'candidate'
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT event_key,task_id,raw_sha256,raw_message FROM inbound_messages').fetchall() == before
    reader.get_thread_minimal.assert_not_called()
    reader.get_raw_message.assert_not_called()
