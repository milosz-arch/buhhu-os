"""Durable single-attempt provider stop semantics on real isolated PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock,patch
import pytest
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.core import Conflict,Forbidden,TaskService
from buhhu.db import connect
from buhhu.integrations.apollo_sequence_stop import FinishRequestReceipt

TEAM='1'*24;SEQ='2'*24;CONTACT='3'*24;JOB='4'*24


def transport():
    return Mock(allow_requests=True,team_id=TEAM,expected_email='owner@company.invalid',
        request_finish=Mock(return_value=FinishRequestReceipt('requested',SEQ,CONTACT,JOB)))


def prepare(service,owner,**kwargs):
    source=kwargs.pop('source_task_id',None) or service.create(owner,title='Synthetic inbound source',approval_required=False)['id']
    args=dict(request_key='fixture-stop',source_task_id=source,account_email='owner@company.invalid',
        team_id=TEAM,sequence_id=SEQ,contact_id=CONTACT,contact_email='buyer@company.invalid',reason='Synthetic stop test')
    args.update(kwargs)
    return ApolloFinishIntents(service).prepare(owner,**args)


def test_prepare_and_replay_use_one_core_task_and_no_approval(service,owner):
    source=service.create(owner,title='Source')['id']
    first=prepare(service,owner,source_task_id=source)
    again=prepare(service,owner,source_task_id=source)
    assert first==again
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n']==1
        assert c.execute('SELECT approval FROM tasks WHERE id=%s',(first['task_id'],)).fetchone()['approval']=='not_required'
    with pytest.raises(Conflict):prepare(service,owner,source_task_id=source,contact_id='5'*24)


def test_disabled_by_default_has_no_network(service,owner):
    row=prepare(service,owner);t=transport()
    with pytest.raises(Forbidden):ApolloFinishIntents(service,transport=t).run_once(owner,row['request_key'])
    t.request_finish.assert_not_called()


def test_claim_commits_before_network_and_replay_never_resubmits(service,owner):
    row=prepare(service,owner);t=transport()
    def external(**kwargs):
        # New connection sees the committed attempting state while provider runs.
        assert ApolloFinishIntents(TaskService(service.database_url)).get(owner,row['request_key'])['status']=='attempting'
        return FinishRequestReceipt('requested',SEQ,CONTACT,JOB)
    t.request_finish.side_effect=external
    runner=ApolloFinishIntents(service,transport=t,enabled=True)
    first=runner.run_once(owner,row['request_key']);again=runner.run_once(owner,row['request_key'])
    assert first==again and first['status']=='requested' and not first['stop_confirmed']
    t.request_finish.assert_called_once()
    assert service.get(row['task_id'])['status']=='waiting'


def test_provider_timeout_is_uncertain_not_retryable(service,owner):
    row=prepare(service,owner);t=transport();t.request_finish.side_effect=OSError('PRIVATE provider details')
    runner=ApolloFinishIntents(service,transport=t,enabled=True)
    assert runner.run_once(owner,row['request_key'])['status']=='uncertain'
    assert runner.run_once(owner,row['request_key'])['retry_allowed'] is False
    t.request_finish.assert_called_once()


def test_two_workers_make_at_most_one_external_request(service,owner):
    row=prepare(service,owner);t=transport();gate=Barrier(2)
    def run():
        gate.wait()
        return ApolloFinishIntents(TaskService(service.database_url),transport=t,enabled=True).run_once(owner,row['request_key'])
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:run(),range(2)))
    assert all(r['status'] in ('attempting','requested') for r in results)
    t.request_finish.assert_called_once()


def test_interrupted_claim_cannot_be_run_again(service,owner):
    row=prepare(service,owner)
    with connect(service.database_url) as c:c.execute("UPDATE apollo_finish_intents SET status='attempting',attempt_token='00000000-0000-4000-8000-000000000001' WHERE request_key=%s",(row['request_key'],))
    runner=ApolloFinishIntents(service,transport=transport(),enabled=True)
    assert runner.hold_interrupted(owner,row['request_key'])['status']=='uncertain'
    assert runner.run_once(owner,row['request_key'])['status']=='uncertain'
    runner.transport.request_finish.assert_not_called()


def test_wrong_transport_or_terminal_task_never_calls_provider(service,owner):
    row=prepare(service,owner);t=transport();t.team_id='a'*24
    with pytest.raises(Forbidden):ApolloFinishIntents(service,transport=t,enabled=True).run_once(owner,row['request_key'])
    t.request_finish.assert_not_called()
    task=service.get(row['task_id']);service.transition(owner,task['id'],'cancelled',version=task['version'],reason='Cancel fixture')
    t.team_id=TEAM
    with pytest.raises(Conflict):ApolloFinishIntents(service,transport=t,enabled=True).run_once(owner,row['request_key'])
    t.request_finish.assert_not_called()


def test_late_acknowledgement_does_not_reopen_cancelled_core_task(service,owner):
    row=prepare(service,owner);t=transport()
    def external(**kwargs):
        task=service.get(row['task_id']);service.transition(owner,task['id'],'cancelled',version=task['version'],reason='Cancel while in flight')
        return FinishRequestReceipt('requested',SEQ,CONTACT,JOB)
    t.request_finish.side_effect=external
    assert ApolloFinishIntents(service,transport=t,enabled=True).run_once(owner,row['request_key'])['status']=='requested'
    assert service.get(row['task_id'])['status']=='cancelled'


def test_prepare_failure_rolls_back_core_task_and_intent(service,owner):
    source=service.create(owner,title='Source')['id']
    with connect(service.database_url) as c:before=c.execute('SELECT count(*) AS n FROM tasks').fetchone()['n']
    original=TaskService._event
    def fail_after_insert(self,conn,actor,kind,*args,**kwargs):
        if kind=='apollo_finish_prepared':raise RuntimeError('forced rollback after intent insert')
        return original(self,conn,actor,kind,*args,**kwargs)
    with patch.object(TaskService,'_event',fail_after_insert):
        with pytest.raises(RuntimeError):prepare(service,owner,source_task_id=source)
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM tasks').fetchone()['n']==before
        assert c.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n']==0

def test_lost_database_acknowledgement_after_external_attempt_never_retries(service,owner):
    row=prepare(service,owner);t=transport();runner=ApolloFinishIntents(service,transport=t,enabled=True)
    with patch.object(TaskService,'_change',side_effect=RuntimeError('forced outcome transaction rollback')):
        with pytest.raises(RuntimeError):runner.run_once(owner,row['request_key'])
    assert runner.get(owner,row['request_key'])['status']=='attempting'
    assert runner.run_once(owner,row['request_key'])['status']=='attempting'
    t.request_finish.assert_called_once()
    assert runner.hold_interrupted(owner,row['request_key'])['status']=='uncertain'

def test_process_death_during_provider_call_leaves_durable_claim(service,owner):
    row=prepare(service,owner);t=transport();t.request_finish.side_effect=SystemExit('simulated process death')
    runner=ApolloFinishIntents(service,transport=t,enabled=True)
    with pytest.raises(SystemExit):runner.run_once(owner,row['request_key'])
    fresh=ApolloFinishIntents(TaskService(service.database_url),transport=t,enabled=True)
    assert fresh.get(owner,row['request_key'])['status']=='attempting'
    assert fresh.run_once(owner,row['request_key'])['status']=='attempting'
    t.request_finish.assert_called_once()


def test_wrong_receipt_target_is_held_for_reconciliation(service,owner):
    row=prepare(service,owner);t=transport()
    t.request_finish.return_value=FinishRequestReceipt('requested',SEQ,'a'*24,JOB)
    result=ApolloFinishIntents(service,transport=t,enabled=True).run_once(owner,row['request_key'])
    assert result['status']=='uncertain' and result['job_id'] is None



def test_transport_local_part_mismatch_cannot_start_attempt(service,owner):
    row=prepare(service,owner);t=transport();t.expected_email='OWNER@company.invalid'
    runner=ApolloFinishIntents(service,transport=t,enabled=True)
    with pytest.raises(Forbidden):runner.run_once(owner,row['request_key'])
    t.request_finish.assert_not_called()
    assert runner.get(owner,row['request_key'])['status']=='prepared'
