"""Actual executor policy boundaries with durable claims and fake I/O."""
import pytest
from buhhu.core import Forbidden
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.db import connect
from test_apollo_send_attempts import setup

@pytest.mark.parametrize('decision',[False,None,1,'true'])
def test_non_true_policy_prevents_claim_and_io(service,owner,decision):
 saved,t,_=setup(service,owner)
 runner=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=lambda **kw:decision)
 with pytest.raises(Forbidden):runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
 with connect(service.database_url) as conn:
  assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n']==0

def test_policy_rechecked_after_draft_read_and_stops_send(service,owner):
 saved,t,_=setup(service,owner);calls=[]
 def policy(**kw):
  assert kw['conn'].execute('SELECT 1 AS n').fetchone()['n']==1
  assert str(kw['review']['id'])==saved['review_id']
  calls.append(True);return len(calls)==1
 runner=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=policy)
 assert runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])['status']=='held'
 assert len(calls)==2
 t.read_draft.assert_called_once();t.send_now.assert_not_called()

def test_policy_exception_is_safe_and_rolls_back_claim(service,owner):
 saved,t,_=setup(service,owner)
 def policy(**kw):raise ValueError('private-provider-payload')
 runner=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=policy)
 with pytest.raises(Forbidden) as error:runner.run_once(owner,saved['review_id'],expected_digest=saved['digest'])
 assert str(error.value)=='Campaign eligibility check failed'
 t.read_draft.assert_not_called();t.send_now.assert_not_called()
