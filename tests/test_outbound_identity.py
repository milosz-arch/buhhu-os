import base64
from dataclasses import replace
import pytest
from buhhu.bd.outbound_identity import OutboundIdentityStore
from buhhu.bd.inbound_store import InboundStore
from buhhu.core import Conflict
from buhhu.db import connect
from test_dispatch import setup
from test_apollo_sent_identity import fixture

def test_provider_evidence_persists_then_stored_reply_routes_without_caller_index(setup,owner):
 bd,queue,company,draft=setup
 with connect(bd.database_url) as c:
  payload=c.execute('SELECT payload FROM bd_message_versions WHERE message_id=%s AND version=1',(draft['message_id'],)).fetchone()['payload']
 args=fixture();expected=replace(args['expected'],sender=payload['sender'],recipient=payload['recipient'])
 args['expected']=expected;args['profile']['email']=expected.sender;args['gmail_mailbox']=expected.sender
 args['apollo_message'].update(from_email=expected.sender,to_email=expected.recipient)
 args['raw_message']=('From: '+expected.sender+'\r\nTo: '+expected.recipient+'\r\nMessage-ID: <fixture@example.invalid>\r\nSubject: fixture\r\n\r\nBody').encode()
 ledger=OutboundIdentityStore(bd)
 first=ledger.record(owner,draft['message_id'],version=1,**args)
 assert ledger.record(owner,draft['message_id'],version=1,**args)==first
 raw=('From: '+expected.recipient+'\r\nIn-Reply-To: <fixture@example.invalid>\r\nSubject: Re: fixture\r\n\r\nHello').encode()
 staged=InboundStore(bd.tasks).ingest_gmail_batch(owner,mailbox_id=expected.sender,responses=[dict(id='reply-id',threadId='gmail-thread',raw=base64.urlsafe_b64encode(raw).decode())])
 route=ledger.route_reply(owner,event_key=staged.inserted_keys[0])
 assert route['route']['status']=='candidate'
 assert route['route']['candidates'][0]['message_id']==str(draft['message_id'])
 assert not route['business_processed'] and not route['stop_requested']
 args['raw_message']+=b'changed'
 with pytest.raises(Conflict):ledger.record(owner,draft['message_id'],version=1,**args)
 with connect(bd.database_url) as c:
  assert c.execute('SELECT count(*) AS n FROM outbound_identity_observations').fetchone()['n']==1
  assert c.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n']==0
