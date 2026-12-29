from unittest.mock import Mock
import pytest
from buhhu.integrations.apollo_mail_transport import ApolloMailTransport
from buhhu.integrations.apollo_sequence_stop import ApolloStopError
from test_apollo_draft_check import E,payload

def transport(enabled=True):
 return ApolloMailTransport('fictional-key',expected_team_id='5'*24,expected=E,allow_send=enabled)

def profile():return dict(id=E.user_id,team_id='5'*24,email=E.sender)

def test_disabled_and_invalid_id_zero_io():
 t=transport(False);t._request=Mock()
 for mid in ('4'*24,'bad'):
  with pytest.raises(ApolloStopError):t.send_now(mid)
 t._request.assert_not_called()

def test_exact_fixed_paths_and_no_retry():
 t=transport();t._request=Mock(side_effect=[profile(),{'emailer_messages':[payload()['emailer_message']]},{'emailer_message':{'id':'4'*24,'status':'scheduled'}}])
 assert t.send_now('4'*24)==dict(id='4'*24,status='scheduled')
 calls=t._request.call_args_list
 assert [c.args[0] for c in calls]==['GET','GET','POST']
 assert calls[1].args[1].startswith('/api/v1/emailer_messages/search?')
 assert calls[2].args==('POST','/api/v1/emailer_messages/'+'4'*24+'/send_now',{})

@pytest.mark.parametrize('field',['id','team_id','email'])
def test_wrong_account_prevents_search_or_send(field):
 t=transport();p=profile();p[field]='wrong';t._request=Mock(return_value=p)
 with pytest.raises(ApolloStopError):t.send_now('4'*24)
 assert t._request.call_count==1

def test_changed_body_prevents_send():
 t=transport();p=payload()['emailer_message'];p['body_html']='changed'
 t._request=Mock(side_effect=[profile(),{'emailer_messages':[p]}])
 with pytest.raises(ApolloStopError):t.send_now('4'*24)
 assert t._request.call_count==2

def test_status_is_read_request_only():
 t=transport();t._request=Mock(side_effect=[profile(),dict(id='4'*24,status='completed')])
 assert t.read_send_status('4'*24)['status']=='completed'
 assert t._request.call_args.args==('POST','/api/v1/emailer_messages/email_send_status',{'id':'4'*24})
