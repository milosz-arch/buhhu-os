from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from test_review_server import running,request,bootstrap,Forms
from test_apollo_draft_check import E,payload

def test_http_review_protected_exact_decision(service,owner):
 bd=BDService(service.database_url,tasks=service)
 server=ReviewServer(bd)
 source=service.create(owner,title='Draft source')['id']
 saved=server.apollo_reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 path='/apollo-review?id='+saved['review_id']
 with running(server):
  assert request(server,path=path)[0]==403
  cookie=bootstrap(server)
  status,headers,body=request(server,path=path,cookie=cookie)
  assert status==200
  assert '&lt;p&gt;Exact HTML&lt;/p&gt;' in body and E.recipient in body
  forms=Forms();forms.feed(body)
  form=forms.forms[0];form.update(decision='approve',reason='Reviewed fixture')
  assert request(server,'POST','/apollo-decision',data=form,cookie=cookie)[0]==403
  stale=dict(form,expected_digest='a'*64)
  assert request(server,'POST','/apollo-decision',data=stale,cookie=cookie,origin=server.origin)[0]==409
  assert request(server,'POST','/apollo-decision',data=form,cookie=cookie,origin=server.origin)[0]==303
  assert request(server,'POST','/apollo-decision',data=form,cookie=cookie,origin=server.origin)[0]==409
  assert server.apollo_reviews.get(owner,saved['review_id'])['decision']=='approve'
  assert 'action="/apollo-decision"' not in request(server,path=path,cookie=cookie)[2]


def test_pending_queue_links_and_removes_decided_review(service,owner):
 bd=BDService(service.database_url,tasks=service)
 server=ReviewServer(bd)
 source=service.create(owner,title='Draft source')['id']
 saved=server.apollo_reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 with running(server):
  assert request(server,path='/apollo-reviews')[0]==403
  cookie=bootstrap(server)
  status,_,body=request(server,path='/apollo-reviews',cookie=cookie)
  assert status==200 and saved['review_id'] in body and E.subject in body
  assert request(server,path='/apollo-reviews?unexpected=1',cookie=cookie)[0]==400
  server.apollo_reviews.decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='reject',reason='Fixture')
  body=request(server,path='/apollo-reviews',cookie=cookie)[2]
  assert saved['review_id'] not in body and 'Brak draftów' in body


def test_attempt_result_visible_in_review_without_network(service,owner):
 from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
 from test_apollo_send_attempts import setup
 saved,t,runner=setup(service,owner)
 runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 runner.observe(owner,saved['review_id'])
 before=t.mock_calls[:]
 server=ReviewServer(BDService(service.database_url,tasks=service))
 with running(server):
  cookie=bootstrap(server)
  status,_,page=request(server,path='/apollo-review?id='+saved['review_id'],cookie=cookie)
  assert status==200 and 'Apollo raportuje completed' in page
  assert 'nie potwierdza dostarczenia' in page
 assert t.mock_calls==before


def test_http_explicit_release_and_revoke_never_send(service,owner):
 from datetime import datetime,timedelta,timezone
 from buhhu.bd.apollo_send_grants import ApolloSendGrants
 from buhhu.db import connect
 server=ReviewServer(BDService(service.database_url,tasks=service))
 source=service.create(owner,title='Source')['id']
 saved=server.apollo_reviews.prepare(owner,source_task_id=source,expected=E,provider_draft=payload())
 server.apollo_reviews.decide(owner,saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Fixture')
 with running(server):
  cookie=bootstrap(server)
  form=dict(csrf=server.csrf_token,review_id=saved['review_id'],expected_digest=saved['digest'],operation='grant',expires_at=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat())
  assert request(server,'POST','/apollo-release',data=form,cookie=cookie)[0]==403
  assert request(server,'POST','/apollo-release',data=dict(form,csrf='wrong'),cookie=cookie,origin=server.origin)[0]==403
  assert request(server,'POST','/apollo-release',data=dict(form,expires_at='bad'),cookie=cookie,origin=server.origin)[0]==400
  assert request(server,'POST','/apollo-release',data=form,cookie=cookie,origin=server.origin)[0]==303
  assert ApolloSendGrants(service).get(owner,saved['review_id'])['active']
  page=request(server,path='/apollo-review?id='+saved['review_id'],cookie=cookie)[2]
  assert 'Zgoda: Aktywna' in page
  assert request(server,'POST','/apollo-release',data=dict(form,operation='revoke',expires_at=''),cookie=cookie,origin=server.origin)[0]==303
  assert ApolloSendGrants(service).get(owner,saved['review_id'])['revoked']
  assert request(server,'POST','/apollo-release',data=form,cookie=cookie,origin=server.origin)[0]==409
 with connect(service.database_url) as conn:
  assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0


def test_http_execution_joins_grant_send_and_status_without_resubmit(service,owner):
 from test_apollo_send_attempts import setup
 saved,t,runner=setup(service,owner)
 from unittest.mock import Mock
 # This fake-provider HTTP fixture explicitly supplies eligibility; production
 # runtime still requires its durable Attio-backed checker.
 runner.send_policy=Mock(return_value=True)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runner)
 with running(server):
  cookie=bootstrap(server)
  page=request(server,path='/apollo-review?id='+saved['review_id'],cookie=cookie)[2]
  assert 'Wykonaj jedną próbę wysyłki' in page
  form=dict(csrf=server.csrf_token,review_id=saved['review_id'],expected_digest=saved['digest'],operation='send_once')
  assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
  assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
  t.send_now.assert_called_once()
  assert request(server,'POST','/apollo-execute',data=dict(form,operation='observe'),cookie=cookie,origin=server.origin)[0]==303
  page=request(server,path='/apollo-review?id='+saved['review_id'],cookie=cookie)[2]
  assert 'Apollo raportuje completed' in page
  assert 'Wykonaj jedną próbę wysyłki' not in page
  assert runner.send_policy.call_count==2

def test_execution_disabled_instance_never_calls_provider(service,owner):
 from test_apollo_send_attempts import setup
 saved,t,runner=setup(service,owner)
 server=ReviewServer(BDService(service.database_url,tasks=service))
 with running(server):
  cookie=bootstrap(server)
  form=dict(csrf=server.csrf_token,review_id=saved['review_id'],expected_digest=saved['digest'],operation='send_once')
  assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==403
  t.send_now.assert_not_called()
