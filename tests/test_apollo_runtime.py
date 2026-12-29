from unittest.mock import patch
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from test_apollo_send_attempts import setup
from test_apollo_draft_check import E,payload
from test_review_server import running,request,bootstrap

def test_panel_dpapi_loader_fixed_transport_durable_execution_and_status(service,owner):
 saved,_,_=setup(service,owner)
 profile=dict(id=E.user_id,team_id='5'*24,email=E.sender)
 responses=[profile,{'emailer_messages':[payload()['emailer_message']]},profile,{'emailer_messages':[payload()['emailer_message']]},{'emailer_message':dict(id='4'*24,status='scheduled')},profile,dict(id='4'*24,status='completed')]
 executor=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,send_policy=lambda **kw: True)
 server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=executor)
 with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fictional-key') as loader, patch('buhhu.integrations.apollo_mail_transport.ApolloMailTransport._request',side_effect=lambda *a,**k:responses.pop(0)) as http:
  with running(server):
   cookie=bootstrap(server)
   form=dict(csrf=server.csrf_token,review_id=saved['review_id'],expected_digest=saved['digest'],operation='send_once')
   assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
   assert request(server,'POST','/apollo-execute',data=dict(form,operation='observe'),cookie=cookie,origin=server.origin)[0]==303
   assert 'Apollo raportuje completed' in request(server,path='/apollo-review?id='+saved['review_id'],cookie=cookie)[2]
   assert request(server,'POST','/apollo-execute',data=form,cookie=cookie,origin=server.origin)[0]==303
  assert not responses
  assert sum(c.args[1].endswith('/send_now') for c in http.call_args_list)==1
  loader.assert_called_with(E.sender)


def test_live_runtime_without_policy_blocks_before_credentials(service,owner):
 import pytest
 from buhhu.core import Forbidden
 saved,_,_=setup(service,owner)
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24)
 with patch('buhhu.bd.apollo_runtime.load_saved_key') as loader:
  with pytest.raises(Forbidden,match='eligibility integration unavailable'):
   runtime.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
  loader.assert_not_called()
 from buhhu.db import connect
 with connect(service.database_url) as conn:
  assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0


def test_live_runtime_status_observation_does_not_require_new_send_policy(service,owner):
 saved,transport,runner=setup(service,owner)
 runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24)
 transport.read_send_status.return_value={'id':'4'*24,'status':'completed'}
 with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fictional-key'),patch('buhhu.bd.apollo_runtime.ApolloMailTransport',return_value=transport):
  assert runtime.observe(owner,saved['review_id'])['status']=='completed'


def test_review_hides_new_send_without_policy_but_keeps_observation(service,owner):
 from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
 from buhhu.bd.review_server import render_apollo_review
 saved,_,_=setup(service,owner)
 review=ApolloDraftReviews(service).get(owner,saved['review_id'])
 html=render_apollo_review(review,'csrf',grant={'active':True,'revoked':False,'expires_at':'fixture'},execution_enabled=True,send_enabled=False)
 assert 'value="send_once"' not in html
 assert 'integracja kwalifikacji odbiorcy' in html
 html=render_apollo_review(review,'csrf',attempt={'status':'accepted'},execution_enabled=True,send_enabled=False)
 assert 'value="observe"' in html
 assert 'value="send_once"' not in html
