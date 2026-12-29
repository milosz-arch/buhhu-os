"""Real review identity ledger and passive routing; no real provider calls."""
import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from datetime import datetime,timedelta,timezone
import pytest
from buhhu.core import Actor,Conflict,Forbidden,InvalidInput,TaskService
from buhhu.db import connect
from buhhu.bd.apollo_review_identity import ApolloReviewIdentityStore
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.inbound_store import InboundStore
from test_apollo_recipient_policy import context,WORKSPACE_ID,E
from test_apollo_draft_check import payload


def evidence(mid='4'*24,gmail='gmail-message'):
 raw=('From: '+E.sender+'\r\nTo: '+E.recipient+'\r\nMessage-ID: <fixture@example.invalid>\r\nSubject: Fixture\r\n\r\nBody').encode()
 return dict(proof_kind='fixed_host_read',profile=dict(id=E.user_id,team_id='5'*24,email=E.sender),apollo_message=dict(id=mid,user_id=E.user_id,email_account_id=E.email_account_id,contact_id=E.contact_id,from_email=E.sender,to_email=E.recipient,status='completed',provider_message_id=gmail,provider_thread_id='gmail-thread'),gmail_mailbox=E.sender,gmail_message_id=gmail,gmail_thread_id='gmail-thread',raw_message=raw)


def fixture(service,owner,*,bound=True):
 saved,t,runner,p=context(service,owner,bind=bound)
 if not bound:runner=ApolloSendAttempts(service,transport=t,enabled=True)
 runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 assert runner.observe(owner,saved['review_id'])['status']=='completed'
 ledger=ApolloReviewIdentityStore(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 return saved,t,ledger


def record(ledger,owner,saved,**changes):
 args=evidence();args.update(changes)
 return ledger.record(owner,saved['review_id'],expected_digest=saved['digest'],**args)


def inbound(service,owner,*,sender=E.recipient,thread='gmail-thread',refs='<fixture@example.invalid>',mid='reply-id'):
 raw=('From: '+sender+'\r\nTo: '+E.sender+'\r\nMessage-ID: <'+mid+'@example.invalid>\r\nIn-Reply-To: '+refs+'\r\nSubject: Re: Fixture\r\n\r\nHello').encode()
 staged=InboundStore(service).ingest_gmail_batch(owner,mailbox_id=E.sender,responses=[dict(id=mid,threadId=thread,raw=base64.urlsafe_b64encode(raw).decode())])
 return staged.inserted_keys[0]


def test_exact_completed_review_identity_routes_to_real_attio_context(service,owner):
 saved,t,ledger=fixture(service,owner)
 observed=record(ledger,owner,saved)
 assert record(ledger,owner,saved)==observed
 t.reset_mock()
 event=inbound(service,owner)
 result=ledger.route_reply(owner,event_key=event)
 assert result['route']['status']=='candidate'
 assert result['person_sync_key']=='req-person-1'
 assert result['route']['candidates'][0]['message_id']==saved['review_id']
 assert result['routing_namespace']=='apollo_review_attio'
 assert not result['business_processed'] and not result['stop_requested'] and not result['sender_authenticated']
 t.send_now.assert_not_called();t.read_draft.assert_not_called()
 with connect(service.database_url) as c:
  assert c.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n']==1
  assert c.execute('SELECT count(*) AS n FROM bd_messages').fetchone()['n']==0
  assert c.execute('SELECT state,suppressed FROM apollo_recipient_controls').fetchone()==dict(state='active',suppressed=False)


def test_actual_identity_without_recipient_context_is_held_without_fabrication(service,owner):
 saved,t,ledger=fixture(service,owner,bound=False)
 record(ledger,owner,saved)
 result=ledger.route_reply(owner,event_key=inbound(service,owner))
 assert result['route']['status']=='held'
 assert result['route']['reason']=='verified_recipient_context_missing'
 assert result['route']['matched_review_ids']==[saved['review_id']]
 assert result['person_sync_key'] is None and not result['stop_requested']


@pytest.mark.parametrize('field',['profile','apollo_message','gmail_mailbox'])
def test_wrong_evidence_never_creates_ledger(service,owner,field):
 saved,t,ledger=fixture(service,owner)
 args=evidence()
 if field=='profile':args[field]['team_id']='9'*24
 elif field=='apollo_message':args[field]['provider_message_id']='other'
 else:args[field]='other@company.invalid'
 with pytest.raises(InvalidInput):ledger.record(owner,saved['review_id'],expected_digest=saved['digest'],**args)
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n']==0


def test_uncompleted_attempt_cannot_gain_observed_identity(service,owner):
 saved,t,runner,p=context(service,owner)
 runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 ledger=ApolloReviewIdentityStore(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 with pytest.raises(Forbidden):record(ledger,owner,saved)


def test_concurrent_replay_records_one_identity_and_changed_raw_conflicts(service,owner):
 saved,t,ledger=fixture(service,owner);barrier=Barrier(2)
 def work():barrier.wait(timeout=5);return record(ledger,owner,saved)
 with ThreadPoolExecutor(max_workers=2) as pool:
  futures=[pool.submit(work) for _ in range(2)]
  assert futures[0].result(timeout=15)==futures[1].result(timeout=15)
 with pytest.raises(Conflict):record(ledger,owner,saved,raw_message=evidence()['raw_message']+b' changed')
 with connect(service.database_url) as c:
  assert c.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n']==1
  assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_review_identity_observed'").fetchone()['n']==1


def test_identity_audit_failure_rolls_back_ledger(service,owner):
 saved,t,ledger=fixture(service,owner)
 original=TaskService._event;reached=[]
 def fail(self,conn,actor,kind,*args,**kwargs):
  if kind=='apollo_review_identity_observed':reached.append(True);raise RuntimeError('Audit fixture')
  return original(self,conn,actor,kind,*args,**kwargs)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError):record(ledger,owner,saved)
 assert reached==[True]
 with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n']==0


@pytest.mark.parametrize('case',['sender','unmatched','conflict'])
def test_unsafe_inbound_never_becomes_business_binding(service,owner,case):
 saved,t,ledger=fixture(service,owner);record(ledger,owner,saved);t.reset_mock()
 if case=='sender':event=inbound(service,owner,sender='other@company.invalid')
 elif case=='unmatched':event=inbound(service,owner,thread='other-thread',refs='<other@example.invalid>')
 else:
  event=inbound(service,owner)
  raw=b'From: other@company.invalid\r\n\r\nDifferent payload'
  InboundStore(service).ingest_gmail_batch(owner,mailbox_id=E.sender,responses=[dict(id='reply-id',threadId='gmail-thread',raw=base64.urlsafe_b64encode(raw).decode())])
 result=ledger.route_reply(owner,event_key=event)
 assert result['route']['status']!='candidate' and result['person_sync_key'] is None
 assert not result['business_processed'] and not result['stop_requested']
 t.send_now.assert_not_called()


def second_review(service,owner,saved,t,*,bound=True):
 source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
 body=payload();body['emailer_message']['id']='6'*24
 other=ApolloDraftReviews(service).prepare(owner,source_task_id=source,expected=E,provider_draft=body)
 ApolloDraftReviews(service).decide(owner,other['review_id'],expected_digest=other['digest'],decision='approve',reason='Fixture')
 ApolloSendGrants(service).grant(owner,other['review_id'],expected_digest=other['digest'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
 if bound:
  from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
  ApolloRecipientPolicy(service,workspace_id=WORKSPACE_ID).bind_review(owner,other['review_id'],person_sync_key='req-person-1',expected_digest=other['digest'],reason='Fixture')
 t.read_draft.return_value=body;t.send_now.return_value={'id':'6'*24,'status':'scheduled'};t.read_send_status.return_value={'id':'6'*24,'status':'completed'}
 runner=ApolloSendAttempts(service,transport=t,enabled=True)
 runner.run_once(owner,other['review_id'],expected_digest=other['digest']);runner.observe(owner,other['review_id'])
 return other


def test_gmail_message_id_cannot_bind_to_second_review(service,owner):
 saved,t,ledger=fixture(service,owner);record(ledger,owner,saved)
 other=second_review(service,owner,saved,t)
 with pytest.raises(Conflict):ledger.record(owner,other['review_id'],expected_digest=other['digest'],**evidence(mid='6'*24))


@pytest.mark.parametrize('bound',[True,False])
def test_multiple_matching_identities_never_silently_drop_an_unbound_candidate(service,owner,bound):
 saved,t,ledger=fixture(service,owner);record(ledger,owner,saved)
 other=second_review(service,owner,saved,t,bound=bound)
 ledger.record(owner,other['review_id'],expected_digest=other['digest'],**evidence(mid='6'*24,gmail='gmail-second-message'))
 result=ledger.route_reply(owner,event_key=inbound(service,owner))
 assert result['route']['status']=='ambiguous' if bound else result['route']['status']=='held'
 assert result['person_sync_key'] is None and not result['stop_requested']


def test_non_owner_cannot_read_or_record_identity(service,owner):
 saved,t,ledger=fixture(service,owner)
 stranger=Actor('other','human')
 with pytest.raises(Forbidden):record(ledger,stranger,saved)
 with pytest.raises(Forbidden):ledger.route_reply(stranger,event_key='gmail-inbound:'+'0'*64)


def test_runtime_routes_locally_without_loading_credentials(service,owner):
 from buhhu.bd.apollo_runtime import ApolloRuntime
 saved,t,ledger=fixture(service,owner);record(ledger,owner,saved)
 event=inbound(service,owner)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
 with patch('buhhu.bd.apollo_runtime.load_saved_key',side_effect=AssertionError('No credentials for passive routing')):
  assert runtime.route_reply(owner,event_key=event)['route']['status']=='candidate'
 assert t.send_now.call_count==1  # Fixture send only; routing never sends.
 missing=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24)
 with pytest.raises(Forbidden):missing.route_reply(owner,event_key=event)


def test_modified_stored_raw_is_held(service,owner):
 saved,t,ledger=fixture(service,owner);record(ledger,owner,saved)
 event=inbound(service,owner)
 with connect(service.database_url) as conn:
  conn.execute("UPDATE inbound_messages SET raw_message=raw_message || %s WHERE event_key=%s",(b' changed',event))
 result=ledger.route_reply(owner,event_key=event)
 assert result['route']['reason']=='inbound_integrity_mismatch'
 assert result['person_sync_key'] is None and not result['stop_requested']
