"""Real PostgreSQL transactions and failure races; every transport is fictional."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from psycopg.types.json import Jsonb

from buhhu.bd.dispatch import DispatchRehearsal, SyntheticAsyncMailbox
from buhhu.bd.service import BDService, CHECKS, now
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput
from buhhu.db import connect


@pytest.fixture
def setup(service, owner):
    bd = BDService(service.database_url, tasks=service)
    bd.seed(owner)
    company = bd.research(owner, 'dispatch', event_id='research')['company_id']
    contact = bd.add_contact(owner, company, name='Fictional buyer', email='buyer@company-dispatch.invalid',
                             role='Technical owner', source='mock://buyer')
    bd.eligibility(owner, contact['id'], checks=dict.fromkeys(CHECKS, True),
                   valid_until=now() + timedelta(days=1), reason='Fictional checks')
    draft = bd.draft(owner, contact['id'])
    bd.decide(owner, draft['message_id'], version=1, decision='approve', reason='Exact fictional copy')
    return bd, DispatchRehearsal(bd), company, draft


def prepare(setup, owner):
    bd, queue, company, draft = setup
    queue.prepare(owner, draft['message_id'], version=1)
    return bd, queue, company, draft


def observation(row, *, status='simulated_sent', provider_id=None):
    payload = row['payload']
    return {'synthetic': True, 'delivered': False, 'status': status,
            'transport_key': row['transport_key'], 'digest': row['digest'],
            'sender': payload['sender'], 'recipient': payload['recipient'],
            'provider_message_id': provider_id or 'mock-message:' + row['digest']}


def outbox(bd, draft):
    with connect(bd.database_url) as conn:
        return conn.execute('SELECT * FROM bd_outbox WHERE message_id=%s AND version=1',
                            (draft['message_id'],)).fetchone()


def test_prepared_claim_acceptance_and_reconciliation_use_existing_records(setup, owner):
    bd, queue, company, draft = prepare(setup, owner)
    staged = queue.get(owner, draft['message_id'], version=1)
    assert staged['status'] == 'prepared' and staged['attempts'] == 0
    assert queue.prepare(owner, draft['message_id'], version=1) == staged
    accepted = queue.dispatch(owner, draft['message_id'], version=1)
    assert accepted['status'] == 'simulated_accepted' and accepted['attempts'] == 1
    assert accepted['receipt']['delivered'] is False
    assert bd.message(draft['message_id'])['status'] == 'approved'
    assert bd.tasks.get(draft['approval_task_id'])['status'] == 'review'
    sent = queue.reconcile(owner, draft['message_id'], version=1,
                           receipt=observation(outbox(bd, draft)), source='mock://status/message')
    assert sent['status'] == 'simulated_sent'
    assert bd.tasks.get(draft['approval_task_id'])['status'] == 'done'
    assert bd.company(company)['status'] == 'contacted'
    assert queue.reconcile(owner, draft['message_id'], version=1,
                            receipt=observation(outbox(bd, draft)), source='mock://status/message') == sent
    assert queue.dispatch(owner, draft['message_id'], version=1) == sent
    assert queue.prepare(owner, draft['message_id'], version=1) == sent
    reply = bd.reply(owner, draft['message_id'], event_id='reply', intent='interested',
                     text='Fictional reply', source='mock://reply')
    assert reply['task_id'] and bd.company(company)['status'] == 'engaged'


@pytest.mark.parametrize('actor', [Actor('bd-sweep'), Actor('stranger', 'human')])
def test_only_owner_can_operate_dispatch(setup, owner, actor):
    bd, queue, _, draft = prepare(setup, owner)
    for operation in (queue.get, queue.prepare, queue.dispatch, queue.recover):
        with pytest.raises(Forbidden):
            operation(actor, draft['message_id'], version=1)
    with pytest.raises(Forbidden):
        queue.reconcile(actor, draft['message_id'], version=1,
                        receipt=observation(outbox(bd, draft)), source='mock://status')


@pytest.mark.parametrize('mutation', ['expired_approval', 'expired_eligibility', 'contact', 'payload', 'grant', 'core'])
def test_prepared_intent_rechecks_approval_and_eligibility_before_claim(setup, owner, mutation):
    bd, queue, _, draft = prepare(setup, owner)
    with connect(bd.database_url) as conn:
        if mutation == 'expired_approval':
            conn.execute("UPDATE bd_approvals SET expires_at=clock_timestamp()-interval '1 second'")
        elif mutation == 'expired_eligibility':
            conn.execute("UPDATE bd_contacts SET eligibility_until=clock_timestamp()-interval '1 second'")
        elif mutation == 'contact':
            conn.execute("UPDATE bd_contacts SET email='changed@company-dispatch.invalid'")
        elif mutation == 'payload':
            payload = {**draft['payload'], 'body': 'Unapproved change'}
            conn.execute('UPDATE bd_outbox SET payload=%s', (Jsonb(payload),))
        elif mutation == 'grant':
            conn.execute('DELETE FROM bd_approvals')
        elif mutation == 'core':
            task = bd.tasks.using(conn).get(draft['approval_task_id'])
            bd.tasks.using(conn).transition(owner, task['id'], 'cancelled', version=task['version'], reason='Withdraw approval')
    class MustNotCall:
        def simulate_submit(self, *args, **kwargs):
            pytest.fail('Cancelled action reached simulator')
    queue.simulator = MustNotCall()
    result = queue.dispatch(owner, draft['message_id'], version=1)
    assert result['status'] == 'cancelled' and result['attempts'] == 0
    assert result['error_code']
    assert any(a['action_kind'] == 'blocked' for a in bd.actions())
    assert queue.dispatch(owner, draft['message_id'], version=1) == result


def test_generic_task_approval_is_insufficient_to_prepare(setup, owner):
    bd, queue, _, draft = setup
    with connect(bd.database_url) as conn:
        conn.execute('DELETE FROM bd_approvals')
    with pytest.raises(Forbidden):
        queue.prepare(owner, draft['message_id'], version=1)
    assert outbox(bd, draft) is None


def test_timeout_cannot_retry_through_new_worker_legacy_path_or_revision(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    class Timeout:
        calls = 0
        def simulate_submit(self, *args, **kwargs):
            self.calls += 1
            raise TimeoutError('PRIVATE: must not appear in persisted exception or audit')
    sim = Timeout()
    queue.simulator = sim
    uncertain = queue.dispatch(owner, draft['message_id'], version=1)
    assert uncertain['status'] == 'uncertain' and uncertain['receipt'] is None
    fresh = DispatchRehearsal(bd, simulator=sim)
    assert fresh.dispatch(owner, draft['message_id'], version=1) == uncertain
    with pytest.raises(Conflict, match='durable dispatch'):
        bd.send(owner, draft['message_id'], version=1, event_id='legacy-bypass')
    with pytest.raises(Conflict, match='Reconcile'):
        bd.revise(owner, draft['message_id'], version=1, subject='Changed', body='New', reason='Retry')
    assert sim.calls == 1
    with connect(bd.database_url) as conn:
        text = str(conn.execute('SELECT * FROM bd_audit').fetchall()) + str(conn.execute('SELECT * FROM tasks').fetchall())
        assert 'PRIVATE' not in text


@pytest.mark.parametrize('bad', ['missing', 'recipient', 'sender', 'digest', 'key', 'delivered', 'live', 'extra'])
def test_invalid_or_mismatched_acknowledgement_is_uncertain(setup, owner, bad):
    bd, queue, _, draft = prepare(setup, owner)
    class BadReceipt:
        def simulate_submit(self, payload, *, transport_key):
            result = SyntheticAsyncMailbox().simulate_submit(payload, transport_key=transport_key)
            if bad == 'missing':
                return {}
            field, value = {'recipient': ('recipient', 'other@example.invalid'),
                            'sender': ('sender', 'other@example.invalid'),
                            'digest': ('digest', 'bad'), 'key': ('transport_key', 'bad'),
                            'delivered': ('delivered', True), 'live': ('synthetic', False),
                            'extra': ('untrusted_secret_field', 'do not store')}[bad]
            result[field] = value
            return result
    queue.simulator = BadReceipt()
    result = queue.dispatch(owner, draft['message_id'], version=1)
    assert result['status'] == 'uncertain' and result['attempts'] == 1 and result['receipt'] is None


class WorkerCrash(BaseException):
    pass


def test_process_death_preserves_claim_and_expired_lease_does_not_resubmit(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    class Crash:
        def simulate_submit(self, *args, **kwargs):
            raise WorkerCrash()
    queue.simulator = Crash()
    with pytest.raises(WorkerCrash):
        queue.dispatch(owner, draft['message_id'], version=1)
    fresh = DispatchRehearsal(bd)
    assert fresh.recover(owner, draft['message_id'], version=1)['status'] == 'dispatching'
    with connect(bd.database_url) as conn:
        conn.execute("UPDATE bd_outbox SET lease_until=clock_timestamp()-interval '1 second'")
    result = fresh.recover(owner, draft['message_id'], version=1)
    assert result['status'] == 'uncertain' and result['attempts'] == 1
    assert fresh.dispatch(owner, draft['message_id'], version=1) == result
    assert fresh.recover(owner, draft['message_id'], version=1) == result


def test_claim_commits_before_io_and_concurrent_workers_submit_only_once(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    entered, release = Event(), Event()
    class Blocking:
        calls = 0
        def simulate_submit(self, payload, *, transport_key):
            self.calls += 1
            entered.set()
            assert release.wait(15), 'Test release timed out'
            return SyntheticAsyncMailbox().simulate_submit(payload, transport_key=transport_key)
    sim = Blocking()
    queue.simulator = sim
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(queue.dispatch, owner, draft['message_id'], version=1)
        try:
            assert entered.wait(15)
            # Independent connection sees the committed attempt while I/O is blocked.
            row = outbox(bd, draft)
            assert row['status'] == 'dispatching' and row['attempt_token'] and row['attempts'] == 1
            second = pool.submit(DispatchRehearsal(bd, simulator=sim).dispatch, owner, draft['message_id'], version=1)
            assert second.result(timeout=10)['status'] == 'dispatching'
        finally:
            release.set()
        assert first.result(timeout=10)['status'] == 'simulated_accepted'
    assert sim.calls == 1


@pytest.mark.parametrize('suppress', [False, True])
def test_stop_before_dispatch_cancels_prepared_action(setup, owner, suppress):
    bd, queue, company, draft = prepare(setup, owner)
    bd.stop(owner, company, reason='Human takeover or opt-out', suppress=suppress)
    result = queue.dispatch(owner, draft['message_id'], version=1)
    assert result['status'] == 'cancelled' and result['attempts'] == 0 and result['stop_requested']
    assert bd.company(company)['status'] == ('suppressed' if suppress else 'human_owned')


@pytest.mark.parametrize('suppress', [False, True])
def test_stop_during_io_stays_durable_and_late_success_does_not_reopen_company(setup, owner, suppress):
    bd, queue, company, draft = prepare(setup, owner)
    entered, release = Event(), Event()
    class Blocking:
        def simulate_submit(self, payload, *, transport_key):
            entered.set()
            assert release.wait(15)
            return SyntheticAsyncMailbox().simulate_submit(payload, transport_key=transport_key)
    queue.simulator = Blocking()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(queue.dispatch, owner, draft['message_id'], version=1)
        try:
            assert entered.wait(15)
            bd.stop(owner, company, reason='Stop during submit', suppress=suppress)
            with connect(bd.database_url) as conn:
                conn.execute("UPDATE bd_outbox SET lease_until=clock_timestamp()-interval '1 second'")
            assert queue.recover(owner, draft['message_id'], version=1)['status'] == 'uncertain'
        finally:
            release.set()
        result = future.result(timeout=10)
    assert result['status'] == 'simulated_accepted' and result['stop_requested']
    result = queue.reconcile(owner, draft['message_id'], version=1,
                             receipt=observation(outbox(bd, draft)), source='mock://late-status')
    assert result['status'] == 'simulated_sent' and result['stop_requested']
    assert bd.company(company)['status'] == ('suppressed' if suppress else 'human_owned')
    assert any(a['action_kind'] == 'blocked' and a['status'] == 'blocked' for a in bd.actions())


def test_prepared_revision_cancels_old_intent_and_requires_new_exact_approval(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    revised = bd.revise(owner, draft['message_id'], version=1, subject='New subject', body='New body', reason='Edit copy')
    assert outbox(bd, draft)['status'] == 'cancelled' and outbox(bd, draft)['attempts'] == 0
    assert queue.dispatch(owner, draft['message_id'], version=1)['status'] == 'cancelled'
    with pytest.raises(Forbidden):
        queue.prepare(owner, draft['message_id'], version=2)
    bd.decide(owner, draft['message_id'], version=2, decision='approve', reason='Approve new version')
    assert queue.prepare(owner, draft['message_id'], version=2)['digest'] == revised['digest']


def test_confirmed_no_send_never_rearms_old_grant_but_allows_new_reviewed_version(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    class Timeout:
        def simulate_submit(self, *args, **kwargs):
            raise TimeoutError()
    queue.simulator = Timeout()
    queue.dispatch(owner, draft['message_id'], version=1)
    evidence = observation(outbox(bd, draft), status='confirmed_not_sent')
    result = queue.reconcile(owner, draft['message_id'], version=1, receipt=evidence, source='mock://negative-proof')
    assert result['status'] == 'confirmed_not_sent'
    assert queue.dispatch(owner, draft['message_id'], version=1) == result
    assert queue.prepare(owner, draft['message_id'], version=1) == result
    revised = bd.revise(owner, draft['message_id'], version=1, subject='Reviewed again', body='Rechecked', reason='New approval required')
    assert revised['version'] == 2


def test_reconciliation_rejects_wrong_identity_real_sources_and_conflicting_terminal_events(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    queue.dispatch(owner, draft['message_id'], version=1)
    evidence = observation(outbox(bd, draft))
    with pytest.raises(InvalidInput):
        queue.reconcile(owner, draft['message_id'], version=1, receipt=evidence, source='https://untrusted.invalid')
    with pytest.raises(Conflict, match='identity'):
        queue.reconcile(owner, draft['message_id'], version=1,
                        receipt={**evidence, 'provider_message_id': 'mock-message:other'}, source='mock://status')
    with pytest.raises(Conflict):
        queue.reconcile(owner, draft['message_id'], version=1,
                        receipt={**evidence, 'status': 'confirmed_not_sent'}, source='mock://status')
    result = queue.reconcile(owner, draft['message_id'], version=1, receipt=evidence, source='mock://status')
    with pytest.raises(Conflict):
        queue.reconcile(owner, draft['message_id'], version=1,
                        receipt={**evidence, 'status': 'simulated_accepted'}, source='mock://status')
    assert queue.get(owner, draft['message_id'], version=1) == result


def test_legacy_simulation_cannot_be_mixed_with_durable_dispatch(setup, owner):
    bd, queue, _, draft = setup
    bd.send(owner, draft['message_id'], version=1, event_id='old-path')
    with pytest.raises(Conflict, match='legacy'):
        queue.prepare(owner, draft['message_id'], version=1)


def test_late_conflicting_acknowledgement_cancels_new_version_and_reopens_attention(setup, owner):
    bd, queue, _, draft = prepare(setup, owner)
    entered, release = Event(), Event()
    class Blocking:
        def simulate_submit(self, payload, *, transport_key):
            entered.set()
            assert release.wait(20)
            return SyntheticAsyncMailbox().simulate_submit(payload, transport_key=transport_key)
    queue.simulator = Blocking()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(queue.dispatch, owner, draft['message_id'], version=1)
        try:
            assert entered.wait(15)
            with connect(bd.database_url) as conn:
                conn.execute("UPDATE bd_outbox SET lease_until=clock_timestamp()-interval '1 second'")
            queue.recover(owner, draft['message_id'], version=1)
            queue.reconcile(owner, draft['message_id'], version=1,
                            receipt=observation(outbox(bd, draft), status='confirmed_not_sent'),
                            source='mock://mistaken-negative-observation')
            assert not any(a['action_kind'] == 'blocked' and a['status'] == 'blocked' for a in bd.actions())
            bd.revise(owner, draft['message_id'], version=1, subject='New version', body='New copy', reason='Re-review')
            bd.decide(owner, draft['message_id'], version=2, decision='approve', reason='New exact grant')
            queue.prepare(owner, draft['message_id'], version=2)
        finally:
            release.set()
        late = future.result(timeout=10)
    assert late['status'] == 'uncertain' and late['error_code'] == 'late_receipt_conflict'
    assert late['stop_requested']
    assert queue.get(owner, draft['message_id'], version=2)['status'] == 'cancelled'
    assert any(a['action_kind'] == 'blocked' and a['status'] == 'blocked' for a in bd.actions())
    with connect(bd.database_url) as conn:
        audit = conn.execute("SELECT details FROM bd_audit WHERE reason=%s",
                             ('Late acknowledgement conflicts with reconciled evidence',)).fetchone()['details']
        assert audit['previous_receipt']['status'] == 'confirmed_not_sent'
        assert audit['receipt']['status'] == 'simulated_accepted'
    with pytest.raises(Conflict, match='Reconcile'):
        bd.revise(owner, draft['message_id'], version=2, subject='Again', body='Again', reason='Cannot bypass uncertainty')


def test_acknowledgement_persistence_failure_leaves_claim_for_recovery(setup, owner, monkeypatch):
    import psycopg
    import buhhu.bd.dispatch as module
    bd, queue, _, draft = prepare(setup, owner)
    original = module.connect
    calls = 0
    def database_outage(url):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise psycopg.OperationalError('Simulated database outage after acceptance')
        return original(url)
    monkeypatch.setattr(module, 'connect', database_outage)
    with pytest.raises(psycopg.OperationalError):
        queue.dispatch(owner, draft['message_id'], version=1)
    row = outbox(bd, draft)
    assert row['status'] == 'dispatching' and row['attempts'] == 1 and row['receipt'] is None
    monkeypatch.setattr(module, 'connect', original)
    with connect(bd.database_url) as conn:
        conn.execute("UPDATE bd_outbox SET lease_until=clock_timestamp()-interval '1 second'")
    fresh = DispatchRehearsal(bd)
    assert fresh.recover(owner, draft['message_id'], version=1)['status'] == 'uncertain'
    assert fresh.dispatch(owner, draft['message_id'], version=1)['attempts'] == 1


@pytest.mark.parametrize('event', ['interested', 'negative', 'opt_out', 'ambiguous', 'out_of_office', 'bounce', 'meeting'])
def test_inbound_reply_or_meeting_cancels_an_already_prepared_followup(setup, owner, event):
    bd, queue, _, first = prepare(setup, owner)
    queue.dispatch(owner, first['message_id'], version=1)
    queue.reconcile(owner, first['message_id'], version=1,
                    receipt=observation(outbox(bd, first)), source='mock://status/initial')
    bd.reply(owner, first['message_id'], event_id='initial-interest', intent='interested',
              text='Fictional interest', source='mock://reply/initial')
    contact_id = first['payload']['contact_id']
    followup = bd.draft(owner, contact_id, kind='followup')
    bd.decide(owner, followup['message_id'], version=1, decision='approve', reason='Review exact follow-up')
    queue.prepare(owner, followup['message_id'], version=1)
    if event == 'meeting':
        bd.meeting(owner, contact_id, event_id='meeting', starts_at=now() + timedelta(days=1),
                    kind='intro', acceptance_evidence='mock://meeting/accepted')
    else:
        bd.reply(owner, first['message_id'], event_id='later-reply', intent=event,
                  text='Later fictional reply', source='mock://reply/later')
    result = queue.dispatch(owner, followup['message_id'], version=1)
    assert result['status'] == 'cancelled' and result['attempts'] == 0 and result['stop_requested']
