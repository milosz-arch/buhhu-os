"""Real isolated PostgreSQL; every provider used to produce state is a fake."""
import base64
from datetime import datetime
from unittest.mock import Mock, patch

import pytest
from psycopg.errors import ReadOnlySqlTransaction

from buhhu.bd.apollo_open_cases import ApolloOpenCases
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.bd.inbound_store import InboundStore
from buhhu.core import Actor, Forbidden, InvalidInput
from buhhu.db import connect
from test_apollo_send_attempts import setup
from test_apollo_finish_intents import prepare, transport
from test_apollo_finish_observations import reader
from test_apollo_review_identity import fixture, record, inbound
from test_apollo_outreach_intake import intake  # pytest fixture, fake HTTP only
from test_attio_reply_history import ready, execute
from test_attio_sync_intents import fake_client, prepare_company
from buhhu.integrations.apollo_sequence_stop import NotDispatched
from buhhu.integrations.attio_notes import NoteNotDispatched


def cases(service, owner, kind, **kwargs):
    return [r for r in ApolloOpenCases(service, **kwargs).open_cases(owner)['items'] if r['kind'] == kind]


@pytest.mark.parametrize('state', ['uncertain', 'held', 'attempting'])
def test_send_problem_is_visible_then_disappears_on_real_observation(service, owner, state):
    saved, t, runner = setup(service, owner)
    if state == 'held': t.read_draft.side_effect = TimeoutError('PRIVATE body and key')
    else: t.send_now.side_effect = TimeoutError('PRIVATE body and key') if state == 'uncertain' else SystemExit()
    if state == 'attempting':
        with pytest.raises(SystemExit): runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])
    else: runner.run_once(owner, saved['review_id'], expected_digest=saved['digest'])
    before = list(t.mock_calls)
    item, = cases(service, owner, 'send')
    assert item['id'] == saved['review_id'] and item['action_path'].startswith('/apollo-review?id=')
    datetime.fromisoformat(item['timestamp'])
    assert 'PRIVATE' not in str(item) and list(t.mock_calls) == before
    if state != 'held':
        assert runner.observe(owner, saved['review_id'])['status'] == 'completed'
        assert not cases(service, owner, 'send')


@pytest.mark.parametrize('failure', [TimeoutError('PRIVATE'), NotDispatched('rate_limited'), SystemExit()])
def test_finish_problem_and_authoritative_readback(service, owner, failure):
    row = prepare(service, owner, request_key='private@company.invalid')
    t = transport(); t.request_finish.side_effect = failure
    runner = ApolloFinishIntents(service, transport=t, enabled=True)
    if isinstance(failure, SystemExit):
        with pytest.raises(SystemExit): runner.run_once(owner, row['request_key'])
    else: runner.run_once(owner, row['request_key'])
    item, = cases(service, owner, 'sequence_finish')
    assert item['id'] == row['task_id'] and item['action_path'] == '/apollo-finishes'
    assert 'private@' not in str(item)
    if isinstance(failure, NotDispatched):
        t.request_finish.side_effect = None
        assert runner.run_once(owner, row['request_key'])['status'] == 'requested'
    runner.observe_once(owner, row['request_key'], reader=reader())
    assert not cases(service, owner, 'sequence_finish')
    assert t.request_finish.call_count == (2 if isinstance(failure, NotDispatched) else 1)


def test_unresolved_sync_then_read_only_reconciliation(service, owner):
    client = fake_client(); row = prepare_company(service, owner, client=client)
    sync = AttioSyncIntents(service, client=client, enabled=True)
    assert cases(service, owner, 'attio_sync')[0]['id'] == row['task_id']
    receipt = client.create_company.return_value
    client.create_company.side_effect = TimeoutError('PRIVATE')
    assert sync.run_once(owner, row['request_key'])['status'] == 'uncertain'
    assert len(cases(service, owner, 'attio_sync')) == 1
    from dataclasses import replace
    client.find_company.return_value = replace(receipt, created=False)
    assert sync.reconcile_read_only(owner, row['request_key'])['status'] == 'linked'
    assert not cases(service, owner, 'attio_sync')
    client.create_company.assert_called_once()


@pytest.mark.parametrize('failure', ['before_post', 'timeout', 'crash'])
def test_draft_problem_is_visible_and_successful_explicit_retry_closes_it(intake, service, owner, failure):
    runner, factory, t, args = intake
    original = t.request_json.side_effect
    if failure == 'before_post': factory.side_effect = ValueError('PRIVATE key')
    else:
        def fail(method, path, body=None):
            if method == 'POST': raise TimeoutError('PRIVATE') if failure == 'timeout' else SystemExit()
            return original(method, path, body)
        t.request_json.side_effect = fail
    if failure == 'crash':
        with pytest.raises(SystemExit): runner.prepare(owner, **args)
    else: runner.prepare(owner, **args)
    item, = cases(service, owner, 'draft')
    assert item['id'].isdecimal() and item['action_path'] == '/apollo-outreach' and 'PRIVATE' not in str(item)
    before = list(t.mock_calls)
    cases(service, owner, 'draft')
    assert list(t.mock_calls) == before
    if failure == 'before_post':
        factory.side_effect = None
        assert runner.prepare(owner, **args, retry=True)['status'] == 'prepared'
        assert not cases(service, owner, 'draft')


@pytest.mark.parametrize('failure', [TimeoutError('PRIVATE'), NoteNotDispatched('missing_note_scope'), SystemExit()])
def test_note_problem_is_visible_and_successful_explicit_retry_closes_it(service, owner, failure):
    history, event, context, writer, _ = ready(service, owner)
    writer.append_note.side_effect = failure
    factory = Mock(return_value=writer)
    if isinstance(failure, SystemExit):
        with pytest.raises(SystemExit): execute(history, owner, event, context, factory)
    else: execute(history, owner, event, context, factory)
    item, = cases(service, owner, 'crm_note')
    assert item['action_path'] == '/apollo-crm-history' and 'PRIVATE' not in str(item)
    if isinstance(failure, NoteNotDispatched):
        writer.append_note.side_effect = None
        history.run_once(owner, event_key=event, expected_target_sha256=context['target_sha256'],
                         writer_factory=factory, retry=True)
        assert not cases(service, owner, 'crm_note')


def test_sent_identity_age_then_recorded_identity_and_reply_resolution(service, owner):
    saved, t, store = fixture(service, owner)
    assert not cases(service, owner, 'sent_identity')  # new completion is not overdue
    with connect(service.database_url) as conn:
        conn.execute("UPDATE apollo_send_attempts SET updated_at=clock_timestamp()-interval '31 minutes'")
    assert len(cases(service, owner, 'sent_identity')) == 1
    event = inbound(service, owner)
    result = cases(service, owner, 'unmatched_reply', reply_store=store)
    assert len(result) == 1 and result[0]['id'] == event
    before = list(t.mock_calls)
    record(store, owner, saved)
    assert not cases(service, owner, 'sent_identity')
    assert not cases(service, owner, 'unmatched_reply', reply_store=store)
    assert list(t.mock_calls) == before


def test_projection_is_read_only_and_contains_only_minimal_fields(service, owner):
    saved, _, store = fixture(service, owner)
    inbound(service, owner)
    with connect(service.database_url) as conn:
        before = conn.execute('SELECT count(*) AS n FROM audit_events').fetchone()['n']
    result = ApolloOpenCases(service, reply_store=store).open_cases(owner)
    for item in result['items']:
        assert set(item) == {'kind', 'id', 'timestamp', 'summary', 'action_path'}
        assert all(secret not in str(item) for secret in ('@company.invalid', 'Fixture', 'Hello', 'body_html'))
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM audit_events').fetchone()['n'] == before
    def try_write(conn, actor, **kwargs):
        conn.execute("UPDATE tasks SET title='Must not write'")
    with patch.object(type(store), '_route_reply', side_effect=try_write):
        with pytest.raises(ReadOnlySqlTransaction):
            ApolloOpenCases(service, reply_store=store).open_cases(owner)


def test_limits_order_and_empty_view(service, owner):
    assert ApolloOpenCases(service).open_cases(owner) == dict(items=[], limit=100, has_more=False,
        scan_truncated=False, replies_checked=False)
    for n in range(3):
        prepare_company(service, owner, request_key='bounded-' + str(n),
                        fields=dict(domain=f'fixture{n}.invalid', name='Private company'))
    view = ApolloOpenCases(service, limit=2).open_cases(owner)
    assert len(view['items']) == view['limit'] == 2 and view['has_more']
    assert view['items'] == sorted(view['items'], key=lambda r: (r['timestamp'], r['kind'], r['id']), reverse=True)


def test_nonowner_cannot_open_database_and_limit_is_strict(service):
    with patch('buhhu.bd.apollo_open_cases.connect') as connection:
        with pytest.raises(Forbidden): ApolloOpenCases(service).open_cases(Actor('stranger', 'human'))
        connection.assert_not_called()
    for limit in (True, 0, 101, '10', None):
        with pytest.raises(InvalidInput): ApolloOpenCases(service, limit=limit)


def test_reply_scan_exposes_truncation_without_claiming_exhaustive_search(service, owner):
    _, _, store = fixture(service, owner)
    raw = base64.urlsafe_b64encode(b'From: unknown@example.invalid\r\nSubject: PRIVATE\r\n\r\nPRIVATE').decode()
    responses = [dict(id=f'inbound-{n}', threadId=f'unmatched-{n}', raw=raw) for n in range(101)]
    inbound_store = InboundStore(service)
    inbound_store.ingest_gmail_batch(owner, mailbox_id=store.mailbox, responses=responses[:100])
    inbound_store.ingest_gmail_batch(owner, mailbox_id=store.mailbox, responses=responses[100:])
    result = ApolloOpenCases(service, reply_store=store, limit=3).open_cases(owner)
    assert result['scan_truncated'] and result['has_more'] and result['replies_checked']
    assert len(result['items']) == 3 and 'PRIVATE' not in str(result)
