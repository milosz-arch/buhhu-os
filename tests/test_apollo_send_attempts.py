from datetime import datetime,timedelta,timezone
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
import pytest
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.core import Forbidden,Conflict
from buhhu.db import connect
from test_apollo_draft_check import E,payload

def setup(service,owner):
 reviews=ApolloDraftReviews(service)
 source=service.create(owner,title='Controlled draft source')['id']
 saved=reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 reviews.decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Fixture')
 ApolloSendGrants(service).grant(owner,saved['review_id'],expected_digest=saved['digest'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
 t=Mock(allow_send=True,expected_email=E.sender,user_id=E.user_id,email_account_id=E.email_account_id)
 t.read_draft.return_value=payload()
 t.send_now.return_value=dict(id='4'*24,status='scheduled')
 t.read_send_status.return_value=dict(id='4'*24,status='completed')
 return saved,t,ApolloSendAttempts(service,transport=t,enabled=True)

def test_review_to_single_attempt_to_observed_completion(service,owner):
 s,t,runner=setup(service,owner)
 def send(mid):
  with connect(service.database_url) as c:
   assert c.execute('SELECT status FROM apollo_send_attempts').fetchone()['status']=='attempting'
  return dict(id=mid,status='scheduled')
 t.send_now.side_effect=send
 assert runner.run_once(owner,s['review_id'],expected_digest=s['digest'])['status']=='accepted'
 assert runner.observe(owner,s['review_id'])['status']=='completed'
 assert runner.run_once(owner,s['review_id'],expected_digest=s['digest'])['status']=='completed'
 t.send_now.assert_called_once()
 assert not runner.get(owner,s['review_id'])['delivery_confirmed']

@pytest.mark.parametrize('failure',['changed','timeout','disabled'])
def test_no_resubmit_or_changed_draft_send(service,owner,failure):
 s,t,r=setup(service,owner)
 if failure=='changed':
  p=payload();p['emailer_message']['body_html']='changed';t.read_draft.return_value=p
 if failure=='timeout':t.send_now.side_effect=TimeoutError('private data')
 if failure=='disabled':
  r.enabled=False
  with pytest.raises(Forbidden):r.run_once(owner,s['review_id'],expected_digest=s['digest'])
  t.read_draft.assert_not_called();return
 result=r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 assert result['status']==('held' if failure=='changed' else 'uncertain')
 r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 assert t.send_now.call_count==(0 if failure=='changed' else 1)

def test_two_workers_claim_one_send(service,owner):
 s,t,r=setup(service,owner)
 with ThreadPoolExecutor(max_workers=2) as pool:
  list(pool.map(lambda _:r.run_once(owner,s['review_id'],expected_digest=s['digest']),range(2)))
 t.send_now.assert_called_once()

def test_other_review_cannot_resend_same_apollo_message(service,owner):
 s,t,r=setup(service,owner)
 r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 source=service.create(owner,title='Second source')['id'];reviews=ApolloDraftReviews(service)
 second=reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 reviews.decide(owner,second['review_id'],expected_digest=second['digest'],decision='approve',reason='Fixture')
 ApolloSendGrants(service).grant(owner,second['review_id'],expected_digest=second['digest'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
 with pytest.raises(Conflict):r.run_once(owner,second['review_id'],expected_digest=second['digest'])
 t.send_now.assert_called_once()


def test_fixed_host_adapter_joined_with_review_claim_send_and_status(service,owner):
 from buhhu.integrations.apollo_mail_transport import ApolloMailTransport
 s,_,_=setup(service,owner)
 t=ApolloMailTransport('fictional-key',expected_team_id='5'*24,expected=E,allow_send=True)
 profile=dict(id=E.user_id,team_id='5'*24,email=E.sender)
 responses=[profile,{'emailer_messages':[payload()['emailer_message']]},profile,{'emailer_messages':[payload()['emailer_message']]},{'emailer_message':dict(id='4'*24,status='scheduled')},profile,dict(id='4'*24,status='completed')]
 def http(method,path,body=None):
  if path.endswith('/send_now'):
   with connect(service.database_url) as conn:
    assert conn.execute('SELECT status FROM apollo_send_attempts').fetchone()['status']=='attempting'
  return responses.pop(0)
 t._request=Mock(side_effect=http)
 runner=ApolloSendAttempts(service,transport=t,enabled=True)
 assert runner.run_once(owner,s['review_id'],expected_digest=s['digest'])['status']=='accepted'
 assert runner.observe(owner,s['review_id'])['status']=='completed'
 runner.run_once(owner,s['review_id'],expected_digest=s['digest'])
 assert sum(c.args[1].endswith('/send_now') for c in t._request.call_args_list)==1
 assert not responses


def test_revocation_during_draft_read_blocks_send(service,owner):
 s,t,r=setup(service,owner)
 def read(mid):
  ApolloSendGrants(service).revoke(owner,s['review_id'])
  return payload()
 t.read_draft.side_effect=read
 assert r.run_once(owner,s['review_id'],expected_digest=s['digest'])['status']=='held'
 t.send_now.assert_not_called()

def test_expired_or_missing_grant_blocks_before_io(service,owner):
 s,t,r=setup(service,owner)
 with connect(service.database_url) as conn:
  conn.execute("UPDATE apollo_send_grants SET expires_at=clock_timestamp()-interval '1 second'")
 with pytest.raises(Forbidden):r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 t.read_draft.assert_not_called()


def test_outcome_audit_failure_preserves_claim_and_cannot_resend(service,owner):
 from unittest.mock import patch
 from buhhu.core import TaskService
 s,t,r=setup(service,owner)
 original=TaskService._event
 reached=[]
 def fail(self,conn,actor,kind,*args,**kwargs):
  if kind=='apollo_send_outcome':
   reached.append(kind)
   raise RuntimeError('Injected outcome persistence failure')
  return original(self,conn,actor,kind,*args,**kwargs)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError):r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 assert reached==['apollo_send_outcome']
 assert r.get(owner,s['review_id'])['status']=='attempting'
 r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 t.send_now.assert_called_once()
 assert r.observe(owner,s['review_id'])['status']=='completed'

def test_claim_audit_failure_rolls_back_before_io(service,owner):
 from unittest.mock import patch
 from buhhu.core import TaskService
 s,t,r=setup(service,owner)
 original=TaskService._event
 reached=[]
 def fail(self,conn,actor,kind,*args,**kwargs):
  if kind=='apollo_send_claimed':
   reached.append(kind)
   raise RuntimeError('Injected claim persistence failure')
  return original(self,conn,actor,kind,*args,**kwargs)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError):r.run_once(owner,s['review_id'],expected_digest=s['digest'])
 assert reached==['apollo_send_claimed']
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
 with connect(service.database_url) as conn:
  assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0
