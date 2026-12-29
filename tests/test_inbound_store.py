"""Real PostgreSQL atomicity, replay and races; fictional messages only."""
import base64
from concurrent.futures import ThreadPoolExecutor

import pytest

from buhhu.bd.inbound_store import InboundStore
from buhhu.core import Actor, Forbidden, TaskService
from buhhu.db import connect


def response(identity='mail-1', body=b'Hello', *, broken=False):
    raw = b'From: buyer@company.invalid\r\nSubject: fixture\r\n'
    if broken:
        raw += b'Subject: duplicate\r\n'
    raw += b'\r\n' + body
    return dict(id=identity, threadId='fictional-thread',
                raw=base64.urlsafe_b64encode(raw).decode())


def ingest(service, owner, batch, mailbox='mailbox-fixture'):
    return InboundStore(service).ingest_gmail_batch(owner, mailbox_id=mailbox, responses=batch)


def counts(service):
    with connect(service.database_url) as conn:
        return tuple(conn.execute('SELECT count(*) AS n FROM ' + table).fetchone()['n']
                     for table in ('inbound_messages', 'inbound_content_conflicts', 'tasks', 'audit_events'))


def test_evidence_and_existing_core_task_survive_new_service_instance(service, owner):
    first = ingest(service, owner, [response(), response()])
    assert len(first.inserted_keys) == len(first.created_task_ids) == 1
    assert len(first.duplicate_keys) == 1
    before = counts(service)
    fresh = TaskService(service.database_url, service.owner_id)
    replay = ingest(fresh, owner, [response()])
    assert not replay.inserted_keys and not replay.created_task_ids
    assert replay.duplicate_keys == first.inserted_keys
    assert counts(service) == before
    with connect(service.database_url) as conn:
        row = conn.execute('SELECT * FROM inbound_messages').fetchone()
        assert bytes(row['raw_message']).endswith(b'Hello')
        task = conn.execute('SELECT * FROM tasks WHERE id=%s', (row['task_id'],)).fetchone()
        assert task['status'] == 'inbox' and task['approval'] == 'not_required'
        assert 'buyer@' not in task['description'] and 'Hello' not in task['description']
        assert conn.execute('SELECT count(*) AS n FROM bd_approvals').fetchone()['n'] == 0
        assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n'] == 0


def test_parsing_rejection_is_durable_and_replay_does_not_duplicate_task(service, owner):
    batch = [response(broken=True), response('clean')]
    first = ingest(service, owner, batch)
    assert len(first.rejected_keys) == len(first.inserted_keys) == 1
    assert len(first.created_task_ids) == 2
    before = counts(service)
    assert len(ingest(service, owner, batch).duplicate_keys) == 2
    assert counts(service) == before
    with connect(service.database_url) as conn:
        row = conn.execute("SELECT * FROM inbound_messages WHERE preparation_status='parse_rejected'").fetchone()
        assert row['parse_error'] == 'ERR_DUPLICATE_SINGLETON_HEADER'


def test_late_conflict_has_no_winner_and_replay_is_held(service, owner):
    batch = [response(body=b'A'), response('clean'), response(body=b'B')]
    first = ingest(service, owner, batch)
    assert len(first.inserted_keys) == len(first.conflict_fingerprints) == 1
    assert len(first.created_task_ids) == 2
    before = counts(service)
    second = ingest(service, owner, [response(body=b'A')])
    assert len(second.held_keys) == 1
    assert not second.inserted_keys and not second.created_task_ids and not second.duplicate_keys
    assert counts(service) == before


def test_stored_original_remains_immutable_when_provider_changes_content(service, owner):
    first = ingest(service, owner, [response(body=b'original')])
    conflict = ingest(service, owner, [response(body=b'changed')])
    assert conflict.conflict_fingerprints and not conflict.inserted_keys
    with connect(service.database_url) as conn:
        row = conn.execute('SELECT * FROM inbound_messages WHERE event_key=%s', (first.inserted_keys[0],)).fetchone()
        assert bytes(row['raw_message']).endswith(b'original')
    before = counts(service)
    assert ingest(service, owner, [response(body=b'changed')]).held_keys
    assert counts(service) == before


def test_distinct_mailboxes_and_distinct_provider_ids_stay_distinct(service, owner):
    for mailbox in ('first', 'second'):
        result = ingest(service, owner, [response('a'), response('b')], mailbox)
        assert len(result.inserted_keys) == 2
    assert counts(service)[0] == 4


def test_failure_after_task_and_evidence_insert_rolls_everything_back(service, owner, monkeypatch):
    before = counts(service)
    original = TaskService._event

    def fail(self, conn, actor, kind, *args, **kwargs):
        original(self, conn, actor, kind, *args, **kwargs)
        if kind == 'inbound_staged':
            raise RuntimeError('simulated interruption before commit')

    with monkeypatch.context() as patcher:
        patcher.setattr(TaskService, '_event', fail)
        with pytest.raises(RuntimeError):
            ingest(service, owner, [response()])
    assert counts(service) == before
    assert len(ingest(service, owner, [response()]).inserted_keys) == 1


def test_two_workers_create_one_evidence_record_and_one_task(service, owner):
    before = counts(service)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: ingest(service, owner, [response()]), range(2)))
    assert sum(len(r.inserted_keys) for r in results) == 1
    assert sum(len(r.created_task_ids) for r in results) == 1
    assert sum(len(r.duplicate_keys) for r in results) == 1
    after = counts(service)
    assert after[0] == before[0] + 1 and after[2] == before[2] + 1


def test_non_owner_cannot_stage_evidence(service):
    with pytest.raises(Forbidden):
        ingest(service, Actor('bd-sweep'), [response()])


def test_empty_batch_is_noop_and_has_no_work(service, owner):
    before = counts(service)
    result = ingest(service, owner, [])
    assert not result.created_task_ids and counts(service) == before
