"""Real PostgreSQL policy integration; every provider call below is fake."""
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
import pytest
from buhhu.core import Forbidden,Conflict,InvalidInput,TaskService
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.bd.service import CHECKS
from buhhu.db import connect
from buhhu.integrations.attio_records import RecordReceipt
from test_apollo_send_attempts import setup
from test_apollo_draft_check import E
from test_attio_sync_intents import fake_client,prepare_company,prepare_person,WORKSPACE_ID,OBJECT_IDS,COMPANY_RECORD_ID


def context(service,owner,*,activate=True,qualify=True,bind=True):
 saved,t,_=setup(service,owner)
 review=ApolloDraftReviews(service).get(owner,saved['review_id'])
 source=review['source_task_id']
 cl=fake_client()
 cl.create_company.return_value=RecordReceipt('companies',WORKSPACE_ID,OBJECT_IDS['companies'],COMPANY_RECORD_ID,True)
 sync=AttioSyncIntents(service,client=cl,enabled=True)
 prepare_company(service,owner,client=cl,source_task_id=source)
 sync.run_once(owner,'req-comp-1')
 prepare_person(service,owner,client=cl,source_task_id=source,fields=dict(email=E.recipient,first_name='Test',last_name='Person',full_name='Test Person',company_record_id=COMPANY_RECORD_ID))
 sync.run_once(owner,'req-person-1')
 policy=ApolloRecipientPolicy(service,workspace_id=WORKSPACE_ID)
 assert policy.prepare(owner,company_sync_key='req-comp-1',person_sync_key='req-person-1',reason='Fixture')['state']=='paused'
 if qualify:policy.qualify(owner,'req-person-1',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture evidence')
 if activate:policy.set_state(owner,'req-person-1',state='active',reason='Fixture resume')
 if bind:policy.bind_review(owner,saved['review_id'],person_sync_key='req-person-1',expected_digest=saved['digest'],reason='Fixture association')
 runner=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=policy)
 return saved,t,runner,policy


def send(saved,runner,owner):return runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])


def test_attio_context_qualification_review_release_to_single_send(service,owner):
 s,t,runner,policy=context(service,owner)
 assert send(s,runner,owner)['status']=='accepted'
 assert send(s,runner,owner)['status']=='accepted'
 t.send_now.assert_called_once()


@pytest.mark.parametrize('case',['company_suppressed','contact_suppressed','expired','missing_checks','failed_check','paused','stopped','human_owned','no_binding','no_qualification'])
def test_unqualified_context_cannot_claim_or_read_provider(service,owner,case):
 s,t,runner,p=context(service,owner,bind=case!='no_binding',qualify=case!='no_qualification')
 if case.endswith('_suppressed'):p.suppress(owner,'req-person-1',scope='company' if case.startswith('company') else 'contact',reason='Opt-out fixture')
 elif case in ('paused','stopped','human_owned'):p.set_state(owner,'req-person-1',state=case,reason='Fixture stop')
 elif case in ('expired','missing_checks','failed_check'):
  with connect(service.database_url) as c:
   if case=='expired':c.execute("UPDATE apollo_recipient_controls SET valid_until=clock_timestamp()-interval '1 second'")
   elif case=='missing_checks':c.execute("UPDATE apollo_recipient_controls SET checks='{}'")
   else:c.execute("UPDATE apollo_recipient_controls SET checks=jsonb_set(checks,'{lawful_route}','false')")
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0


def test_suppression_during_read_holds_without_send(service,owner):
 s,t,runner,p=context(service,owner)
 original=t.read_draft.return_value
 def read(mid):
  p.suppress(owner,'req-person-1',scope='company',reason='Stop during provider read')
  return original
 t.read_draft.side_effect=read
 assert send(s,runner,owner)['status']=='held'
 t.send_now.assert_not_called()


def test_qualification_and_resume_never_clear_suppression(service,owner):
 s,t,runner,p=context(service,owner)
 p.suppress(owner,'req-person-1',scope='contact',reason='Opt out')
 p.qualify(owner,'req-person-1',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=2),reason='Updated evidence')
 p.set_state(owner,'req-person-1',state='active',reason='Resume request')
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called()


@pytest.mark.parametrize('case',['recipient','source','workspace','unlinked','receipt','target','record_id'])
def test_identity_drift_blocks_before_provider_io(service,owner,case):
 s,t,runner,p=context(service,owner)
 with connect(service.database_url) as c:
  if case=='recipient':c.execute("UPDATE attio_sync_intents SET natural_key='other@company.invalid' WHERE request_key='req-person-1'")
  elif case=='source':
   other=service.create(owner,title='Unrelated source')['id']
   c.execute("UPDATE attio_sync_intents SET source_task_id=%s WHERE request_key='req-person-1'",(other,))
  elif case=='workspace':c.execute("UPDATE attio_sync_intents SET workspace_id='00000000-0000-4000-8000-000000000099' WHERE request_key='req-person-1'")
  elif case=='unlinked':c.execute("UPDATE attio_sync_intents SET status='uncertain',receipt=NULL WHERE request_key='req-person-1'")
  elif case=='record_id':c.execute("UPDATE attio_sync_intents SET receipt=jsonb_set(receipt,'{record_id}',%s::jsonb) WHERE request_key='req-person-1'",('"00000000-0000-4000-8000-000000000088"',))
  elif case=='receipt':c.execute("UPDATE attio_sync_intents SET receipt=jsonb_set(receipt,'{object_slug}',%s::jsonb) WHERE request_key='req-person-1'",('"companies"',))
  else:c.execute("UPDATE attio_sync_intents SET target=jsonb_set(target,'{fields,email}',%s::jsonb) WHERE request_key='req-person-1'",('"other@company.invalid"',))
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called();t.read_draft.assert_not_called()


def test_runtime_uses_actual_durable_policy_not_allow_all_callback(service,owner):
 s,t,_,p=context(service,owner)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch('buhhu.bd.apollo_runtime.ApolloMailTransport',return_value=t):
  assert runtime.run_once(owner,s['review_id'],expected_digest=s['digest'])['status']=='accepted'
 t.send_now.assert_called_once()


def test_policy_audit_failure_rolls_back_qualification(service,owner):
 s,t,runner,p=context(service,owner,qualify=False)
 original=TaskService._event
 def fail(self,conn,actor,kind,*args,**kwargs):
  if kind=='apollo_recipient_qualified':raise RuntimeError('Audit unavailable')
  return original(self,conn,actor,kind,*args,**kwargs)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError):p.qualify(owner,'req-person-1',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture')
 with connect(service.database_url) as c:assert c.execute('SELECT checks FROM apollo_recipient_controls').fetchone()['checks']=={}
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called()


def test_new_controls_and_binding_do_not_authorize_send_or_modify_synthetic_tables(service,owner):
 s,t,runner,p=context(service,owner,activate=False,qualify=False)
 with connect(service.database_url) as c:
  assert c.execute('SELECT count(*) AS n FROM bd_contacts').fetchone()['n']==0
  assert c.execute('SELECT count(*) AS n FROM bd_companies').fetchone()['n']==0
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called()


@pytest.mark.parametrize('bad',[{},dict(identity=True),{k:1 for k in CHECKS}])
def test_qualification_rejects_missing_or_nonboolean_checks(service,owner,bad):
 s,t,runner,p=context(service,owner,qualify=False)
 with pytest.raises(InvalidInput):p.qualify(owner,'req-person-1',checks=bad,valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture')
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called()


def test_non_owner_cannot_activate_qualify_or_suppress(service,owner):
 from buhhu.core import Actor
 s,t,runner,p=context(service,owner,activate=False,qualify=False)
 other=Actor('other','human')
 with pytest.raises(Forbidden):p.set_state(other,'req-person-1',state='active',reason='Fixture')
 with pytest.raises(Forbidden):p.suppress(other,'req-person-1',scope='company',reason='Fixture')
 with pytest.raises(Forbidden):p.qualify(other,'req-person-1',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture')


def test_panel_runtime_durable_policy_to_provider_ack(service,owner):
 from buhhu.bd.review_server import ReviewServer
 from buhhu.bd.service import BDService
 from test_review_server import running,request,bootstrap
 s,t,_,p=context(service,owner)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
 with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch('buhhu.bd.apollo_runtime.ApolloMailTransport',return_value=t):
  with running(server):
   cookie=bootstrap(server)
   form=dict(csrf=server.csrf_token,review_id=s['review_id'],expected_digest=s['digest'],operation='send_once')
   assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
   assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
 t.send_now.assert_called_once()


def test_panel_policy_denial_keeps_zero_attempts_and_provider_calls(service,owner):
 from buhhu.bd.review_server import ReviewServer
 from buhhu.bd.service import BDService
 from test_review_server import running,request,bootstrap
 s,t,_,p=context(service,owner,qualify=False)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
 with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch('buhhu.bd.apollo_runtime.ApolloMailTransport',return_value=t):
  with running(server):
   cookie=bootstrap(server)
   form=dict(csrf=server.csrf_token,review_id=s['review_id'],expected_digest=s['digest'],operation='send_once')
   assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==403
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0


def test_same_attio_company_record_cannot_get_fresh_unsuppressed_alias_controls(service,owner):
 s,t,runner,p=context(service,owner)
 p.suppress(owner,'req-person-1',scope='company',reason='Company opted out')
 source=ApolloDraftReviews(service).get(owner,s['review_id'])['source_task_id']
 cl=fake_client()
 cl.create_company.return_value=RecordReceipt('companies',WORKSPACE_ID,OBJECT_IDS['companies'],COMPANY_RECORD_ID,True)
 prepare_company(service,owner,client=cl,source_task_id=source,request_key='company-alias',fields={'domain':'alias.invalid','name':'Alias'})
 AttioSyncIntents(service,client=cl,enabled=True).run_once(owner,'company-alias')
 with pytest.raises(Conflict,match='another sync key'):
  p.prepare(owner,company_sync_key='company-alias',person_sync_key='req-person-1',reason='Alias attempt')
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.send_now.assert_not_called()


def test_wrong_workspace_cannot_change_controls(service,owner):
 s,t,runner,p=context(service,owner)
 wrong=ApolloRecipientPolicy(service,workspace_id='00000000-0000-4000-8000-000000000099')
 with pytest.raises(Forbidden,match='workspace mismatch'):wrong.set_state(owner,'req-person-1',state='stopped',reason='Wrong workspace')
 with pytest.raises(Forbidden,match='workspace mismatch'):wrong.suppress(owner,'req-person-1',scope='company',reason='Wrong workspace')
 with connect(service.database_url) as c:
  assert c.execute('SELECT suppressed FROM apollo_company_controls').fetchone()['suppressed'] is False
  assert c.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state']=='active'


@pytest.mark.parametrize('case,reason',[('active','eligible'),('suppressed','suppressed'),('paused','conversation_stopped'),('expired','eligibility_missing_or_expired'),('unbound','binding_missing')])
def test_policy_projection_is_local_and_matches_enforcement(service,owner,case,reason):
 s,t,runner,p=context(service,owner,bind=case!='unbound')
 if case=='suppressed':p.suppress(owner,'req-person-1',scope='contact',reason='Fixture')
 elif case=='paused':p.set_state(owner,'req-person-1',state='paused',reason='Fixture')
 elif case=='expired':
  with connect(service.database_url) as c:c.execute("UPDATE apollo_recipient_controls SET valid_until=clock_timestamp()-interval '1 second'")
 result=p.inspect_review(owner,s['review_id'])
 expected=dict(eligible=case=='active',reason=reason,send_authorized=False)
 if case=='paused':expected['can_activate']=True
 assert result==expected
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0


def test_panel_get_explains_policy_block_without_http_or_mutations(service,owner):
 from buhhu.bd.review_server import ReviewServer
 from buhhu.bd.service import BDService
 from test_review_server import running,request,bootstrap
 s,t,_,p=context(service,owner,qualify=False)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
 with patch('buhhu.bd.apollo_runtime.load_saved_key') as credentials,patch('buhhu.bd.apollo_runtime.ApolloMailTransport') as transport:
  with running(server):
   cookie=bootstrap(server)
   status,_,html=request(server,path='/apollo-review?id='+s['review_id'],cookie=cookie)
   assert status==200
   assert 'Kwalifikacja odbiorcy' in html
   assert 'niepełna, negatywna lub wygasła' in html
   assert 'value="send_once"' not in html
  credentials.assert_not_called();transport.assert_not_called()
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0
