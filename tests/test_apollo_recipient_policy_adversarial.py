"""Corrected Gemini adversarial cases; real PG, fake provider, no live sends."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime,timedelta,timezone
from dataclasses import replace
from unittest.mock import patch
from copy import deepcopy
import pytest
from psycopg.types.json import Jsonb
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.bd.service import CHECKS,digest
from buhhu.core import Actor,Conflict,Forbidden,TaskService
from buhhu.db import connect
from buhhu.integrations.attio_records import RecordReceipt
from test_apollo_draft_check import E,payload
from test_apollo_recipient_policy import context,send
from test_attio_sync_intents import fake_client,prepare_person,WORKSPACE_ID,OBJECT_IDS,COMPANY_RECORD_ID,RECORD_ID

OTHER='00000000-0000-4000-8000-000000000099'


def another_person(service,owner,source,*,record=OTHER):
 cl=fake_client()
 cl.create_person.return_value=RecordReceipt('people',WORKSPACE_ID,OBJECT_IDS['people'],record,True)
 prepare_person(service,owner,client=cl,source_task_id=source,request_key='other-person',fields=dict(email='other@company.invalid',first_name='Other',last_name='Person',full_name='Other Person',company_record_id=COMPANY_RECORD_ID))
 AttioSyncIntents(service,client=cl,enabled=True).run_once(owner,'other-person')


def new_review(service,owner,source,*,recipient=E.recipient):
 expected=replace(E,recipient=recipient)
 body=deepcopy(payload());body['emailer_message']['to_email']=recipient;body['emailer_message']['recipients'][0]['email']=recipient
 saved=ApolloDraftReviews(service).prepare(owner,source_task_id=source,expected=expected,provider_draft=body)
 ApolloDraftReviews(service).decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Fixture')
 ApolloSendGrants(service).grant(owner,saved['review_id'],expected_digest=saved['digest'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
 return saved,body


@pytest.mark.parametrize('case',['source','recipient'])
def test_wrong_source_or_recipient_at_bind_blocks_send(service,owner,case):
 saved,t,runner,p=context(service,owner,bind=False)
 if case=='source':
  source=service.create(owner,title='Unrelated task')['id']
  target,_=new_review(service,owner,source)
 else:
  source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
  target,_=new_review(service,owner,source,recipient='other@company.invalid')
 with pytest.raises(Forbidden,match='recipient or source differs'):
  p.bind_review(owner,target['review_id'],person_sync_key='req-person-1',expected_digest=target['digest'],reason='Wrong bind')
 with pytest.raises(Forbidden):send(target,runner,owner)
 t.read_draft.assert_not_called();t.send_now.assert_not_called()


def test_immutable_binding_cannot_move_to_another_recipient(service,owner):
 saved,t,runner,p=context(service,owner)
 source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
 another_person(service,owner,source)
 p.prepare(owner,company_sync_key='req-comp-1',person_sync_key='other-person',reason='Fixture')
 with pytest.raises((Forbidden,Conflict)):
  p.bind_review(owner,saved['review_id'],person_sync_key='other-person',expected_digest=saved['digest'],reason='Attempt rebind')
 with connect(service.database_url) as c:
  assert c.execute('SELECT person_sync_key FROM apollo_review_recipients WHERE review_id=%s',(saved['review_id'],)).fetchone()['person_sync_key']=='req-person-1'
 t.read_draft.assert_not_called();t.send_now.assert_not_called()


def test_company_suppression_blocks_another_contact_of_same_company(service,owner):
 saved,t,_,p=context(service,owner)
 source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
 another_person(service,owner,source)
 p.prepare(owner,company_sync_key='req-comp-1',person_sync_key='other-person',reason='Fixture')
 p.qualify(owner,'other-person',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture')
 p.set_state(owner,'other-person',state='active',reason='Fixture')
 target,_=new_review(service,owner,source,recipient='other@company.invalid')
 p.bind_review(owner,target['review_id'],person_sync_key='other-person',expected_digest=target['digest'],reason='Fixture')
 p.suppress(owner,'req-person-1',scope='company',reason='Company opt-out')
 runner=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=p)
 with pytest.raises(Forbidden):send(target,runner,owner)
 t.read_draft.assert_not_called();t.send_now.assert_not_called()


def test_actual_concurrent_alias_prepare_preserves_suppressed_control(service,owner):
 saved,t,_,p=context(service,owner)
 source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
 # Different natural key passes Attio intent uniqueness, same record tests policy uniqueness.
 another_person(service,owner,source,record=RECORD_ID)
 p.suppress(owner,'req-person-1',scope='contact',reason='Opt-out')
 barrier=Barrier(2)
 def prepare(key):
  barrier.wait(timeout=5)
  try:return p.prepare(owner,company_sync_key='req-comp-1',person_sync_key=key,reason='Concurrent prepare')['prepared']
  except Conflict:return 'conflict'
 with ThreadPoolExecutor(max_workers=2) as pool:
  futures=[pool.submit(prepare,key) for key in ('req-person-1','other-person')]
  results=[f.result(timeout=15) for f in futures]
 assert results==[True,'conflict']
 with connect(service.database_url) as c:
  rows=c.execute('SELECT person_sync_key,suppressed FROM apollo_recipient_controls').fetchall()
  assert len(rows)==1 and rows[0]['person_sync_key']=='req-person-1' and rows[0]['suppressed'] is True
 t.send_now.assert_not_called()


@pytest.mark.parametrize('operation',['prepare','bind','suppress'])
def test_audit_failure_rolls_back_actual_policy_operation(service,owner,operation):
 saved,t,_,p=context(service,owner,bind=False)
 source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
 if operation=='prepare':another_person(service,owner,source)
 kind={'prepare':'apollo_recipient_prepared','bind':'apollo_review_recipient_bound','suppress':'apollo_recipient_suppressed'}[operation]
 original=TaskService._event;reached=[]
 def fail(self,conn,actor,event,*args,**kwargs):
  if event==kind:reached.append(True);raise RuntimeError('Injected audit failure')
  return original(self,conn,actor,event,*args,**kwargs)
 with patch.object(TaskService,'_event',fail):
  with pytest.raises(RuntimeError,match='Injected audit failure'):
   if operation=='prepare':p.prepare(owner,company_sync_key='req-comp-1',person_sync_key='other-person',reason='Fixture')
   elif operation=='bind':p.bind_review(owner,saved['review_id'],person_sync_key='req-person-1',expected_digest=saved['digest'],reason='Fixture')
   else:p.suppress(owner,'req-person-1',scope='contact',reason='Fixture')
 assert reached==[True]
 with connect(service.database_url) as c:
  assert c.execute('SELECT count(*) AS n FROM apollo_recipient_controls').fetchone()['n']==1
  assert c.execute('SELECT count(*) AS n FROM apollo_review_recipients').fetchone()['n']==0
  assert c.execute('SELECT suppressed FROM apollo_recipient_controls').fetchone()['suppressed'] is False
 t.send_now.assert_not_called();t.read_draft.assert_not_called()


@pytest.mark.parametrize('kind',['human','agent'])
def test_non_owner_cannot_mutate_any_policy_boundary(service,owner,kind):
 saved,t,_,p=context(service,owner)
 caller=Actor('stranger' if kind=='human' else 'buhhu',kind)
 operations=[lambda:p.prepare(caller,company_sync_key='req-comp-1',person_sync_key='req-person-1',reason='Fixture'),lambda:p.qualify(caller,'req-person-1',checks={k:True for k in CHECKS},valid_until=datetime.now(timezone.utc)+timedelta(hours=1),reason='Fixture'),lambda:p.set_state(caller,'req-person-1',state='active',reason='Fixture'),lambda:p.suppress(caller,'req-person-1',scope='company',reason='Fixture'),lambda:p.bind_review(caller,saved['review_id'],person_sync_key='req-person-1',expected_digest=saved['digest'],reason='Fixture')]
 for op in operations:
  with pytest.raises(Forbidden):op()
 t.send_now.assert_not_called()


def test_stop_transition_during_read_prevents_send_with_durable_held_attempt(service,owner):
 saved,t,runner,p=context(service,owner)
 original=t.read_draft.return_value
 def read(mid):p.set_state(owner,'req-person-1',state='stopped',reason='Stopped during read');return original
 t.read_draft.side_effect=read
 assert send(saved,runner,owner)['status']=='held'
 t.read_draft.assert_called_once();t.send_now.assert_not_called()
 with connect(service.database_url) as c:
  rows=c.execute('SELECT status FROM apollo_send_attempts').fetchall()
  assert len(rows)==1 and rows[0]['status']=='held'


@pytest.mark.parametrize('case',['domain','local'])
def test_domain_insensitive_local_exact_identity(service,owner,case):
 saved,t,runner,p=context(service,owner)
 email='buyer@COMPANY.INVALID' if case=='domain' else 'BUYER@company.invalid'
 with connect(service.database_url) as c:
  row=c.execute("SELECT target FROM attio_sync_intents WHERE request_key='req-person-1'").fetchone()
  target=row['target'];target['natural_key']=email;target['fields']['email']=email
  c.execute("UPDATE attio_sync_intents SET natural_key=%s,target=%s,target_sha256=%s WHERE request_key='req-person-1'",(email,Jsonb(target),digest(target)))
 if case=='domain':assert send(saved,runner,owner)['status']=='accepted';t.send_now.assert_called_once()
 else:
  with pytest.raises(Forbidden):send(saved,runner,owner)
  t.read_draft.assert_not_called();t.send_now.assert_not_called()
