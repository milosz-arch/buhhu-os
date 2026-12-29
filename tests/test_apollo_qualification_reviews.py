"""Core agent result -> exact owner review -> qualification, no live I/O."""
from datetime import datetime,timedelta,timezone
from unittest.mock import patch
from copy import deepcopy
import pytest
from buhhu.adapters import AdapterOutput
from buhhu.core import Actor,Conflict,Forbidden,InvalidInput,TaskService
from buhhu.db import connect
from buhhu.bd.apollo_qualification_reviews import ApolloQualificationReviews
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService,CHECKS
from test_apollo_recipient_policy import context,send,WORKSPACE_ID,E
from test_review_server import running,request,bootstrap


def assessment(service,owner,*,case='valid'):
 saved,t,runner,policy=context(service,owner,activate=False,qualify=False)
 proposal=dict(schema_version='apollo-qualification-1',review_id=saved['review_id'],review_digest=saved['digest'],person_sync_key='req-person-1',checks={k:True for k in CHECKS},sources={k:['https://evidence.invalid/research'] for k in CHECKS},valid_until=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())
 result={'recipient_eligibility':proposal}
 evidence=[dict(reference='https://evidence.invalid/research',note='<script>untrusted source text</script>')]
 if case=='unknown':proposal['checks']['lawful_route']=None;proposal['sources']['lawful_route']=[]
 if case=='negative':proposal['checks']['lawful_route']=False
 if case=='expired':proposal['valid_until']=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
 if case=='unreferenced':proposal['sources']['identity']=['https://missing.invalid']
 if case=='synthetic':evidence[0]['synthetic']=True
 task=service.create(owner,title='Existing agent assessment')
 task=service.assign(owner,task['id'],'mock-sweep',version=task['version'],reason='Fixture assessment')
 with patch.object(service.adapters['mock_sweep'],'execute',return_value=AdapterOutput(result,evidence)):
  service.execute(Actor('mock-sweep'),task['id'])
 task=service.get(task['id'])
 reviews=ApolloQualificationReviews(policy)
 return saved,t,runner,policy,task,reviews


def decision(service,owner,saved,task,reviews,*,choice='accept'):
 item=reviews.list_for_review(owner,saved['review_id'])['items'][0]
 return reviews.decide(owner,review_id=saved['review_id'],task_id=task['id'],task_version=item['task_version'],expected_digest=saved['digest'],assessment_fingerprint=item['fingerprint'],decision=choice,reason='Reviewed captured evidence')


def test_agent_execution_owner_acceptance_qualifies_without_activation_or_send(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 assert decision(service,owner,s,task,reviews)==dict(recorded=True,decision='accept',send_authorized=False)
 assert service.get(task['id'])['approval']=='approved'
 with connect(service.database_url) as c:
  row=c.execute('SELECT * FROM apollo_recipient_controls').fetchone()
  assert row['state']=='paused' and row['qualification_task_id']==task['id']
  assert all(row['checks'].values()) and row['qualification_fingerprint']
  assert c.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0
 t.send_now.assert_not_called();t.read_draft.assert_not_called()
 with pytest.raises(Forbidden):send(s,runner,owner)
 p.set_state(owner,'req-person-1',state='active',reason='Separate explicit resume fixture')
 assert send(s,runner,owner)['status']=='accepted'


@pytest.mark.parametrize('case',['unknown','expired'])
def test_unknown_or_expired_assessment_cannot_be_accepted(service,owner,case):
 s,t,runner,p,task,reviews=assessment(service,owner,case=case)
 item=reviews.list_for_review(owner,s['review_id'])['items'][0]
 assert item['acceptable'] is False and item['held'] is False
 with pytest.raises(Forbidden):decision(service,owner,s,task,reviews)
 assert service.get(task['id'])['approval']=='pending'
 t.send_now.assert_not_called()


@pytest.mark.parametrize('case',['unreferenced','synthetic'])
def test_missing_or_synthetic_evidence_is_held(service,owner,case):
 s,t,runner,p,task,reviews=assessment(service,owner,case=case)
 item=reviews.list_for_review(owner,s['review_id'])['items'][0]
 assert item['held'] is True and item['acceptable'] is False
 with pytest.raises(InvalidInput):reviews.decide(owner,review_id=s['review_id'],task_id=task['id'],task_version=task['version'],expected_digest=s['digest'],assessment_fingerprint='0'*64,decision='accept',reason='Fixture')
 assert service.get(task['id'])['approval']=='pending'
 t.send_now.assert_not_called()


def test_negative_assessment_is_recorded_but_never_makes_recipient_eligible(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner,case='negative')
 decision(service,owner,s,task,reviews)
 p.set_state(owner,'req-person-1',state='active',reason='Fixture')
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.read_draft.assert_not_called();t.send_now.assert_not_called()


def test_reject_uses_core_approval_without_qualifying(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 decision(service,owner,s,task,reviews,choice='reject')
 assert service.get(task['id'])['approval']=='rejected'
 with connect(service.database_url) as c:
  row=c.execute('SELECT * FROM apollo_recipient_controls').fetchone()
  assert row['checks']=={} and row['qualification_task_id'] is None
 t.send_now.assert_not_called()


def test_qualification_audit_failure_rolls_back_core_approval_and_domain_write(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 original=TaskService._event;reached=[]
 def fail(self,conn,actor,kind,*a,**kw):
  if kind=='apollo_recipient_qualified':reached.append(True);raise RuntimeError('Audit failure fixture')
  return original(self,conn,actor,kind,*a,**kw)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError):decision(service,owner,s,task,reviews)
 assert reached==[True]
 current=service.get(task['id'])
 assert current['approval']=='pending' and current['version']==task['version']
 with connect(service.database_url) as c:
  row=c.execute('SELECT * FROM apollo_recipient_controls').fetchone()
  assert row['checks']=={} and row['qualification_task_id'] is None
 t.send_now.assert_not_called()


def test_withdrawn_source_invalidates_saved_qualification_before_provider(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 decision(service,owner,s,task,reviews)
 p.set_state(owner,'req-person-1',state='active',reason='Fixture')
 current=service.get(task['id'])
 service.revise(owner,task['id'],version=current['version'],reason='Source requires correction')
 assert p.inspect_review(owner,s['review_id'])['reason']=='qualification_source_stale'
 with pytest.raises(Forbidden):send(s,runner,owner)
 t.read_draft.assert_not_called();t.send_now.assert_not_called()


def test_stale_or_replayed_assessment_cannot_write_again(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 item=reviews.list_for_review(owner,s['review_id'])['items'][0]
 args=dict(review_id=s['review_id'],task_id=task['id'],task_version=item['task_version'],expected_digest=s['digest'],assessment_fingerprint=item['fingerprint'],decision='accept',reason='Fixture')
 with pytest.raises(Conflict):reviews.decide(owner,**dict(args,assessment_fingerprint='0'*64))
 reviews.decide(owner,**args)
 with pytest.raises(Forbidden):reviews.decide(owner,**args)
 t.send_now.assert_not_called()


def test_http_owner_qualification_post_preserves_no_send_and_escapes_sources(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
 item=reviews.list_for_review(owner,s['review_id'])['items'][0]
 with patch('buhhu.bd.apollo_runtime.load_saved_key') as credentials,patch('buhhu.bd.apollo_runtime.ApolloMailTransport') as http:
  with running(server):
   cookie=bootstrap(server)
   status,_,html=request(server,path='/apollo-review?id='+s['review_id'],cookie=cookie)
   assert status==200 and 'Ocena agenta do przeglądu' in html
   assert '&lt;script&gt;untrusted source text&lt;/script&gt;' in html
   assert '<script>untrusted source text</script>' not in html
   form=dict(csrf=server.csrf_token,review_id=s['review_id'],task_id=str(task['id']),task_version=str(item['task_version']),expected_digest=s['digest'],assessment_fingerprint=item['fingerprint'],decision='accept',reason='Reviewed assessment')
   assert request(server,'POST','/apollo-qualification',data=dict(form,csrf='wrong'),cookie=cookie,origin=server.origin)[0]==403
   assert request(server,'POST','/apollo-qualification',data=form,cookie=cookie,origin=server.origin)[0]==303
   assert request(server,'POST','/apollo-qualification',data=form,cookie=cookie,origin=server.origin)[0]==403
  credentials.assert_not_called();http.assert_not_called()
 assert service.get(task['id'])['approval']=='approved'
 t.send_now.assert_not_called()


def test_source_withdrawn_during_draft_read_holds_single_attempt(service,owner):
 s,t,runner,p,task,reviews=assessment(service,owner)
 decision(service,owner,s,task,reviews)
 p.set_state(owner,'req-person-1',state='active',reason='Separate explicit resume fixture')
 original=t.read_draft.return_value
 def read(mid):
  current=service.get(task['id'])
  service.revise(owner,task['id'],version=current['version'],reason='Correct source')
  return original
 t.read_draft.side_effect=read
 assert send(s,runner,owner)['status']=='held'
 t.read_draft.assert_called_once();t.send_now.assert_not_called()
 with connect(service.database_url) as c:
  assert c.execute('SELECT status FROM apollo_send_attempts').fetchone()['status']=='held'
