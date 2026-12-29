"""Readback persistence and ordering on isolated real PostgreSQL."""
from unittest.mock import Mock
import pytest
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.core import Conflict,Forbidden
from buhhu.db import connect
from test_apollo_finish_intents import prepare,transport,TEAM,CONTACT,SEQ


def setup(service,owner):
    row=prepare(service,owner)
    runner=ApolloFinishIntents(service,transport=transport(),enabled=True)
    runner.run_once(owner,row['request_key'])
    return runner,row['request_key']


def reader(status='finished_observed',state='finished',reason='sequence_finished_observed'):
    return Mock(allow_reads=True,team_id=TEAM,expected_email='owner@company.invalid',
        observe=Mock(return_value=dict(status=status,observed_state=state,reason=reason,contact_id=CONTACT,sequence_id=SEQ)))


def test_observation_is_durable_without_task_completion_or_resubmission(service,owner):
    runner,key=setup(service,owner);r=reader()
    result=runner.observe_once(owner,key,reader=r)
    assert result['observation']['status']=='finished_observed'
    assert not result['stop_confirmed'] and not result['retry_allowed']
    assert ApolloFinishIntents(service).latest_observation(owner,key)==result
    assert runner.get(owner,key)['status']=='requested'
    assert service.get(runner.get(owner,key)['task_id'])['status']=='waiting'
    runner.transport.request_finish.assert_called_once()
    r.observe.assert_called_once_with(contact_id=CONTACT,contact_email='buyer@company.invalid',sequence_id=SEQ)


def test_claim_visible_before_read_and_crash_stays_incomplete(service,owner):
    runner,key=setup(service,owner);r=reader()
    def crash(**kwargs):
        assert runner.latest_observation(owner,key)['read_incomplete']
        raise SystemExit('simulated crash')
    r.observe.side_effect=crash
    with pytest.raises(SystemExit):runner.observe_once(owner,key,reader=r)
    assert runner.latest_observation(owner,key)['read_incomplete']


@pytest.mark.parametrize('value',[None,{}, {'status':'finished_observed','observed_state':'finished','reason':'sequence_finished_observed','contact_id':'9'*24,'sequence_id':SEQ}])
def test_bad_receipt_cannot_claim_finished(service,owner,value):
    runner,key=setup(service,owner);r=reader();r.observe.return_value=value
    assert runner.observe_once(owner,key,reader=r)['observation']['status']=='unknown'


def test_provider_error_is_safe_and_does_not_resubmit(service,owner):
    runner,key=setup(service,owner);r=reader();r.observe.side_effect=ValueError('PRIVATE TOKEN')
    result=runner.observe_once(owner,key,reader=r)
    assert result['observation']['reason']=='readback_failed' and 'PRIVATE' not in str(result)
    runner.transport.request_finish.assert_called_once()


def test_newer_started_read_wins_over_late_old_result(service,owner):
    runner,key=setup(service,owner);old=reader()
    def late(**kwargs):
        runner.observe_once(owner,key,reader=reader('not_finished_observed','active','sequence_active_observed'))
        return dict(status='finished_observed',observed_state='finished',reason='sequence_finished_observed',contact_id=CONTACT,sequence_id=SEQ)
    old.observe.side_effect=late
    result=runner.observe_once(owner,key,reader=old)
    assert result['observation']['observed_state']=='active'
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM apollo_finish_observations').fetchone()['n']==2


def test_disabled_wrong_account_and_prepared_are_blocked_before_io(service,owner):
    row=prepare(service,owner);runner=ApolloFinishIntents(service);r=reader()
    with pytest.raises(Conflict):runner.observe_once(owner,row['request_key'],reader=r)
    r.allow_reads=False
    with pytest.raises(Forbidden):runner.observe_once(owner,row['request_key'],reader=r)
    r.observe.assert_not_called()


def test_cancelled_core_task_stays_cancelled_after_read(service,owner):
    runner,key=setup(service,owner);task=service.get(runner.get(owner,key)['task_id'])
    service.transition(owner,task['id'],'cancelled',version=task['version'],reason='Synthetic cancel')
    runner.observe_once(owner,key,reader=reader())
    assert service.get(task['id'])['status']=='cancelled'


def test_wrong_reader_identity_prevents_io(service,owner):
    runner,key=setup(service,owner);r=reader();r.team_id='9'*24
    with pytest.raises(Forbidden):runner.observe_once(owner,key,reader=r)
    r.team_id=TEAM;r.expected_email='OTHER@company.invalid'
    with pytest.raises(Forbidden):runner.observe_once(owner,key,reader=r)
    r.observe.assert_not_called()
    assert runner.latest_observation(owner,key)['observation_id'] is None


def test_new_unknown_read_does_not_reuse_previous_finished_observation(service,owner):
    runner,key=setup(service,owner)
    runner.observe_once(owner,key,reader=reader())
    r=reader();r.observe.return_value=dict(status='unknown',reason='no_status_records',observed_state=None,contact_id=None,sequence_id=None)
    result=runner.observe_once(owner,key,reader=r)
    assert result['observation']['status']=='unknown' and not result['stop_confirmed']



def test_real_readback_adapter_connects_to_durable_store_with_fake_http(service,owner):
    from buhhu.integrations.apollo_finish_readback import ApolloFinishReadback
    runner,key=setup(service,owner)
    wire=Mock(side_effect=[{'id':'8'*24,'team_id':TEAM,'email':'owner@COMPANY.INVALID'},
        {'contact':{'id':CONTACT,'email':'buyer@company.invalid','contact_campaign_statuses':[
            {'id':'membership-1','emailer_campaign_id':SEQ,'status':'finished'}]}}])
    adapter=ApolloFinishReadback(wire,expected_account_email='owner@COMPANY.INVALID',expected_team_id=TEAM,allow_reads=True)
    result=runner.observe_once(owner,key,reader=adapter)
    assert result['observation']['status']=='finished_observed'
    assert [c.args for c in wire.call_args_list]==[('GET','/api/v1/users/api_profile'),('GET','/api/v1/contacts/'+CONTACT)]
    assert not result['stop_confirmed']
