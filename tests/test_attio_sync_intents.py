"""Durable create-or-link Attio sync intent integration test suite."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch
import pytest

from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.integrations.attio_records import AttioRecordError, RecordReceipt

WORKSPACE_ID = '00000000-0000-4000-8000-000000000001'
OBJECT_IDS = {
    'companies': '00000000-0000-4000-8000-000000000002',
    'people': '00000000-0000-4000-8000-000000000003',
}
RECORD_ID = '00000000-0000-4000-8000-000000000004'
COMPANY_RECORD_ID = '00000000-0000-4000-8000-000000000005'


def fake_client(*, allow_writes: bool = True, **kwargs):
    client = Mock()
    client.workspace_slug = kwargs.get('workspace_slug', 'fixture-workspace')
    client.workspace_id = kwargs.get('workspace_id', WORKSPACE_ID)
    client.object_ids = kwargs.get('object_ids', dict(OBJECT_IDS))
    client.allow_writes = allow_writes
    client.find_company.return_value = None
    client.find_person.return_value = None
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], RECORD_ID, True)
    client.create_person.return_value = RecordReceipt('people', WORKSPACE_ID, OBJECT_IDS['people'], RECORD_ID, True)
    return client


def prepare_company(service, owner, client=None, **kwargs):
    cl = client or fake_client()
    source = kwargs.pop('source_task_id', None) or service.create(owner, title='Inbound research', approval_required=False)['id']
    args = {
        'request_key': 'req-comp-1',
        'source_task_id': source,
        'object_slug': 'companies',
        'fields': {'domain': 'kestrel.invalid', 'name': 'Kestrel Robotics'},
    }
    args.update(kwargs)
    return AttioSyncIntents(service, client=cl).prepare(owner, **args)


def prepare_person(service, owner, client=None, **kwargs):
    cl = client or fake_client()
    source = kwargs.pop('source_task_id', None) or service.create(owner, title='Inbound research', approval_required=False)['id']
    args = {
        'request_key': 'req-person-1',
        'source_task_id': source,
        'object_slug': 'people',
        'fields': {
            'email': 'aris.thorne@kestrel.invalid',
            'first_name': 'Aris',
            'last_name': 'Thorne',
            'full_name': 'Dr. Aris Thorne',
            'company_record_id': COMPANY_RECORD_ID,
        },
    }
    args.update(kwargs)
    return AttioSyncIntents(service, client=cl).prepare(owner, **args)


# ---------------------------------------------------------------------------
# 1. Preparation, validation, replay, rollback, and two-workspace independence
# ---------------------------------------------------------------------------

def test_prepare_and_replay_use_one_core_task_and_no_approval(service, owner):
    cl = fake_client()
    source = service.create(owner, title='Source')['id']
    first = prepare_company(service, owner, client=cl, source_task_id=source)
    again = prepare_company(service, owner, client=cl, source_task_id=source)
    assert first == again
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM attio_sync_intents').fetchone()['n'] == 1
        assert c.execute('SELECT approval FROM tasks WHERE id=%s', (first['task_id'],)).fetchone()['approval'] == 'not_required'
    with pytest.raises(Conflict):
        prepare_company(service, owner, client=cl, source_task_id=source, fields={'domain': 'other.invalid', 'name': 'Other'})


def test_prepare_validates_client_metadata_before_db_access(service, owner):
    source = service.create(owner, title='Source')['id']

    # Missing client
    with pytest.raises(InvalidInput, match='Client binding is required'):
        AttioSyncIntents(service, client=None).prepare(
            owner, request_key='req-1', source_task_id=source, object_slug='companies',
            fields={'domain': 'kestrel.invalid', 'name': 'Kestrel'}
        )

    # Malformed workspace UUID
    cl_bad_ws = fake_client(workspace_id='bad-uuid')
    with pytest.raises(InvalidInput, match='invalid_client_metadata'):
        prepare_company(service, owner, client=cl_bad_ws, source_task_id=source)

    # Missing required object slug in object_ids
    cl_bad_objs = fake_client(object_ids={'companies': OBJECT_IDS['companies']})
    with pytest.raises(InvalidInput, match='invalid_client_metadata'):
        prepare_company(service, owner, client=cl_bad_objs, source_task_id=source)


def test_prepare_failure_rolls_back_core_task_and_intent(service, owner):
    source = service.create(owner, title='Source')['id']
    with connect(service.database_url) as c:
        before = c.execute('SELECT count(*) AS n FROM tasks').fetchone()['n']
    original = TaskService._event

    def fail_after_insert(self, conn, actor, kind, *args, **kwargs):
        if kind == 'attio_sync_prepared':
            raise RuntimeError('forced rollback after intent insert')
        return original(self, conn, actor, kind, *args, **kwargs)

    with patch.object(TaskService, '_event', fail_after_insert):
        with pytest.raises(RuntimeError):
            prepare_company(service, owner, source_task_id=source)
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM tasks').fetchone()['n'] == before
        assert c.execute('SELECT count(*) AS n FROM attio_sync_intents').fetchone()['n'] == 0


def test_two_different_keys_same_natural_identity_rejects_second(service, owner):
    cl = fake_client()
    prepare_company(service, owner, client=cl, request_key='key-1', fields={'domain': 'kestrel.invalid', 'name': 'First'})
    with pytest.raises(Conflict, match='Natural identity already bound'):
        prepare_company(service, owner, client=cl, request_key='key-2', fields={'domain': 'kestrel.invalid', 'name': 'Second'})


def test_two_workspaces_allow_same_natural_identity(service, owner):
    ws2_id = '11111111-1111-4111-8111-111111111111'
    cl1 = fake_client(workspace_id=WORKSPACE_ID)
    cl2 = fake_client(workspace_id=ws2_id)

    row1 = prepare_company(service, owner, client=cl1, request_key='ws1-comp', fields={'domain': 'kestrel.invalid', 'name': 'Kestrel'})
    row2 = prepare_company(service, owner, client=cl2, request_key='ws2-comp', fields={'domain': 'kestrel.invalid', 'name': 'Kestrel'})
    assert row1['request_key'] != row2['request_key']
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM attio_sync_intents').fetchone()['n'] == 2


def test_same_request_key_with_different_identities_races_deterministically(service, owner):
    cl = fake_client()
    gate = Barrier(2)

    def prep(domain):
        gate.wait()
        try:
            return AttioSyncIntents(TaskService(service.database_url), client=cl).prepare(
                owner, request_key='raced-key', source_task_id=service.create(owner, title='S', approval_required=False)['id'],
                object_slug='companies', fields={'domain': domain, 'name': 'Name'}
            )
        except Conflict:
            return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(prep, ['domain-a.invalid', 'domain-b.invalid']))
    assert 'conflict' in results
    assert any(isinstance(r, dict) for r in results)


# ---------------------------------------------------------------------------
# 2. Disabled states, owner checks, account verification, and terminal task protection
# ---------------------------------------------------------------------------

def test_owner_checks_enforced_across_all_methods(service, owner):
    stranger = Actor('stranger', 'human')
    agent = Actor('buhhu', 'agent')
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)

    for caller in (stranger, agent):
        with pytest.raises(Forbidden):
            runner.prepare(caller, request_key='k', source_task_id=row['source_task_id'], object_slug='companies', fields={'domain': 'd.invalid', 'name': 'n'})
        with pytest.raises(Forbidden):
            runner.get(caller, row['request_key'])
        with pytest.raises(Forbidden):
            runner.run_once(caller, row['request_key'])
        with pytest.raises(Forbidden):
            runner.reconcile_read_only(caller, row['request_key'])


def test_disabled_by_default_has_no_network(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=False)
    with pytest.raises(Forbidden, match='disabled'):
        runner.run_once(owner, row['request_key'])
    cl.find_company.assert_not_called()
    cl.create_company.assert_not_called()


def test_reconcile_read_only_respects_enabled_flag(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    runner_dis = AttioSyncIntents(service, client=cl, enabled=False)
    with pytest.raises(Forbidden, match='disabled'):
        runner_dis.reconcile_read_only(owner, row['request_key'])
    cl.find_company.assert_not_called()


def test_account_binding_mismatch_prevents_execution(service, owner):
    cl_prep = fake_client(workspace_slug='fixture-workspace')
    row = prepare_company(service, owner, client=cl_prep)
    cl_diff = fake_client(workspace_slug='other-org')
    runner = AttioSyncIntents(service, client=cl_diff, enabled=True)
    with pytest.raises(Forbidden, match='differs from prepared target'):
        runner.run_once(owner, row['request_key'])
    cl_diff.find_company.assert_not_called()


def test_terminal_task_cannot_start_attempt(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    task = service.get(row['task_id'])
    service.transition(owner, task['id'], 'cancelled', version=task['version'], reason='Cancel fixture')
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    with pytest.raises(Conflict, match='Terminal Core task'):
        runner.run_once(owner, row['request_key'])
    cl.find_company.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Create vs Link, adversarial receipts, and concurrency
# ---------------------------------------------------------------------------

def test_existing_record_links_without_creating_or_updating(service, owner):
    cl = fake_client()
    cl.find_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], RECORD_ID, False)
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'linked'
    assert res['receipt']['created'] is False
    assert res['receipt']['record_id'] == RECORD_ID
    cl.find_company.assert_called_once()
    cl.create_company.assert_not_called()
    assert service.get(row['task_id'])['status'] == 'done'


def test_new_company_creates_once_and_completes_task(service, owner):
    cl = fake_client()
    cl.find_company.return_value = None
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'linked'
    assert res['receipt']['created'] is True
    cl.find_company.assert_called_once()
    cl.create_company.assert_called_once()
    assert service.get(row['task_id'])['status'] == 'done'


def test_invalid_query_receipt_never_triggers_create(service, owner):
    # Malformed non-UUID record_id in query receipt must stop execution and become uncertain; NEVER call create!
    cl = fake_client()
    cl.find_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], 'not-a-valid-uuid', False)
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'uncertain'
    cl.find_company.assert_called_once()
    cl.create_company.assert_not_called()


def test_malformed_create_receipt_uuid_is_uncertain(service, owner):
    cl = fake_client()
    cl.find_company.return_value = None
    cl.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], '', True)
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'uncertain'
    assert res['receipt'] is None


def test_person_path_links_and_creates(service, owner):
    cl = fake_client()
    cl.find_person.return_value = None
    row = prepare_person(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'linked'
    assert res['receipt']['object_slug'] == 'people'
    cl.find_person.assert_called_once()
    cl.create_person.assert_called_once()


def test_two_workers_execute_external_call_at_most_once(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    gate = Barrier(2)

    def run():
        gate.wait()
        return AttioSyncIntents(TaskService(service.database_url), client=cl, enabled=True).run_once(owner, row['request_key'])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(r['status'] in ('attempting', 'linked') for r in results)
    cl.create_company.assert_called_once()


# ---------------------------------------------------------------------------
# 4. Uncertainty, timeouts, outcome commit failure, and read-only reconciliation
# ---------------------------------------------------------------------------

def test_transport_timeout_is_uncertain_and_never_retried(service, owner):
    cl = fake_client()
    cl.create_company.side_effect = TimeoutError('Simulated read timeout')
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res1 = runner.run_once(owner, row['request_key'])
    assert res1['status'] == 'uncertain'
    assert res1['retry_allowed'] is False
    res2 = runner.run_once(owner, row['request_key'])
    assert res2['status'] == 'uncertain'
    cl.create_company.assert_called_once()


def test_interrupted_claim_state_in_database(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    with connect(service.database_url) as c:
        c.execute("UPDATE attio_sync_intents SET status='attempting', attempt_token='00000000-0000-4000-8000-000000000001' WHERE request_key=%s", (row['request_key'],))
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'attempting'
    cl.find_company.assert_not_called()
    cl.create_company.assert_not_called()


def test_outcome_commit_failure_never_retries_mutation(service, owner):
    cl = fake_client()
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    with patch.object(TaskService, '_change', side_effect=RuntimeError('forced outcome commit rollback')):
        with pytest.raises(RuntimeError):
            runner.run_once(owner, row['request_key'])
    assert runner.get(owner, row['request_key'])['status'] == 'attempting'
    assert runner.run_once(owner, row['request_key'])['status'] == 'attempting'
    cl.create_company.assert_called_once()


def test_reconcile_read_only_never_calls_create(service, owner):
    cl = fake_client()
    cl.create_company.side_effect = OSError('Network down')
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    runner.run_once(owner, row['request_key'])

    cl.find_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], RECORD_ID, False)
    reconciled = runner.reconcile_read_only(owner, row['request_key'])
    assert reconciled['status'] == 'linked'
    assert reconciled['reconciliation_source'] == 'identity_observation'
    assert reconciled['receipt']['record_id'] == RECORD_ID
    cl.create_company.assert_called_once()


def test_reconciliation_ordering_prevents_older_read_superseding_newer_state(service, owner):
    cl = fake_client()
    cl.create_company.side_effect = TimeoutError('timeout')
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    runner.run_once(owner, row['request_key'])

    with connect(service.database_url) as c:
        c.execute(
            '''UPDATE attio_sync_intents
            SET status='linked', receipt='{"object_slug":"companies","workspace_id":"00000000-0000-4000-8000-000000000001","object_id":"00000000-0000-4000-8000-000000000002","record_id":"00000000-0000-4000-8000-000000000004","created":true}'::jsonb
            WHERE request_key=%s''',
            (row['request_key'],)
        )
    cl.find_company.return_value = None
    res = runner.reconcile_read_only(owner, row['request_key'])
    assert res['status'] == 'linked'
    assert res['receipt']['record_id'] == RECORD_ID


def test_late_acknowledgement_does_not_reopen_cancelled_core_task(service, owner):
    cl = fake_client()

    def cancel_in_flight(**kwargs):
        task = service.get(row['task_id'])
        service.transition(owner, task['id'], 'cancelled', version=task['version'], reason='Cancel while in flight')
        return RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], RECORD_ID, True)

    cl.create_company.side_effect = cancel_in_flight
    row = prepare_company(service, owner, client=cl)
    runner = AttioSyncIntents(service, client=cl, enabled=True)
    res = runner.run_once(owner, row['request_key'])
    assert res['status'] == 'linked'
    assert service.get(row['task_id'])['status'] == 'cancelled'



def test_no_match_readback_persists_unresolved_without_creating_again(service,owner):
 cl=fake_client();row=prepare_company(service,owner,client=cl)
 cl.create_company.side_effect=TimeoutError('fixture')
 runner=AttioSyncIntents(service,client=cl,enabled=True)
 assert runner.run_once(owner,row['request_key'])['status']=='uncertain'
 cl.find_company.return_value=None
 assert runner.reconcile_read_only(owner,row['request_key'])['status']=='uncertain'
 cl.create_company.assert_called_once()
 with connect(service.database_url) as conn:
  observation=conn.execute('SELECT * FROM attio_sync_observations').fetchone()
  assert observation['completed_at'] is not None
  assert observation['result']=={'status':'unresolved'}
