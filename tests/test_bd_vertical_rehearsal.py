"""Joined rehearsal, not production orchestration or verified live identity ledger.

The provider binding and interested classification are explicit fixture inputs.
Every network dependency is fake. This test must never promote synthetic send
receipts into live evidence or claim that routing authenticates an inbound sender.
"""
import base64
from unittest.mock import Mock
import pytest
from buhhu.bd.inbound_store import InboundStore
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.integrations.apollo_finish_readback import ApolloFinishReadback
from buhhu.integrations.apollo_sequence_stop import ApolloSequenceStop
from buhhu.db import connect
from test_dispatch import setup,observation,outbox

TEAM='1'*24;USER='2'*24;CONTACT='3'*24;SEQ='4'*24;JOB='5'*24


@pytest.mark.parametrize('read_state',['finished','active',None])
def test_approved_send_reply_and_scoped_stop_readback(setup,owner,read_state):
    bd,queue,company,draft=setup
    queue.prepare(owner,draft['message_id'],version=1)
    assert queue.dispatch(owner,draft['message_id'],version=1)['status']=='simulated_accepted'
    queue.reconcile(owner,draft['message_id'],version=1,
        receipt=observation(outbox(bd,draft)),source='mock://vertical/sent')
    with connect(bd.database_url) as c:
        message=c.execute('SELECT * FROM bd_messages WHERE id=%s',(draft['message_id'],)).fetchone()
        sent=c.execute('SELECT payload FROM bd_message_versions WHERE message_id=%s AND version=1',(draft['message_id'],)).fetchone()['payload']
    # These IDs are fixture evidence, not verified Gmail/Apollo production IDs.
    index=[dict(mailbox_id='fixture-mailbox',company_id=str(company),contact_id=str(message['contact_id']),
        message_id=str(draft['message_id']),message_version=1,recipient=sent['recipient'],
        provider_thread_id='fixture-thread',rfc_message_id='<fixture-outbound@example.invalid>')]
    raw=('From: '+sent['recipient']+'\r\nIn-Reply-To: <fixture-outbound@example.invalid>\r\n'
        'Subject: Re: fixture\r\n\r\nInterested in discussing this.').encode()
    batch=[dict(id='fixture-reply',threadId='fixture-thread',raw=base64.urlsafe_b64encode(raw).decode())]
    store=InboundStore(bd.tasks)
    staged=store.ingest_gmail_batch(owner,mailbox_id='fixture-mailbox',responses=batch)
    event=staged.inserted_keys[0]
    routed=store.propose_reply_route(owner,event_key=event,outbound_index=index)
    assert routed['route']['status']=='candidate'
    assert routed['route']['candidates'][0]['message_id']==str(draft['message_id'])
    assert not routed['business_processed'] and not routed['stop_requested']
    # Explicit owner-supplied synthetic intent, never classified from arbitrary text.
    bd.reply(owner,draft['message_id'],event_id='vertical-reply',intent='interested',
        text='Synthetic interest',source='mock://vertical/reply')
    assert bd.company(company)['status']=='engaged'
    profile={'id':USER,'team_id':TEAM,'email':'owner@company.invalid'}
    contact={'contact':{'id':CONTACT,'email':sent['recipient'],'emailer_campaign_ids':[SEQ]}}
    ack={'entity_progress_job':{'id':JOB,'job_type':'sequence_remove_stop_contacts','user_id':USER,
        'entity_ids':[CONTACT],'params':{'sequence_ids':[SEQ],'mode':'mark_as_finished'}}}
    transport=ApolloSequenceStop('fictional-key',expected_account_email='owner@company.invalid',expected_team_id=TEAM,allow_requests=True)
    transport._request=Mock(side_effect=[profile,contact,ack])
    stops=ApolloFinishIntents(bd.tasks,transport=transport,enabled=True)
    stops.prepare(owner,request_key=event,source_task_id=routed['task_id'],account_email='owner@company.invalid',
        team_id=TEAM,sequence_id=SEQ,contact_id=CONTACT,contact_email=sent['recipient'],reason='Synthetic meaningful reply')
    assert stops.run_once(owner,event)['status']=='requested'
    current={'contact':{'id':CONTACT,'email':sent['recipient']}}
    if read_state is not None:
        current['contact']['contact_campaign_statuses']=[{'id':'fixture-membership','emailer_campaign_id':SEQ,'status':read_state}]
    reader=ApolloFinishReadback(Mock(side_effect=[profile,current]),expected_account_email='owner@company.invalid',expected_team_id=TEAM,allow_reads=True)
    result=stops.observe_once(owner,event,reader=reader)
    assert result['observation']['status']==({'finished':'finished_observed','active':'not_finished_observed',None:'unknown'}[read_state])
    assert not result['stop_confirmed'] and not result['retry_allowed']
    # Replay intake and command cannot duplicate inbound work or mutation.
    assert not store.ingest_gmail_batch(owner,mailbox_id='fixture-mailbox',responses=batch).created_task_ids
    stops.run_once(owner,event)
    assert [call.args[0] for call in transport._request.call_args_list]==['GET','GET','POST']
    with connect(bd.database_url) as c:
        assert c.execute('SELECT status FROM bd_sequences WHERE id=%s',(message['sequence_id'],)).fetchone()['status']=='stopped'
        assert c.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n']==1
        assert c.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n']==1
        assert c.execute('SELECT status FROM tasks WHERE id=%s',(routed['task_id'],)).fetchone()['status']=='inbox'
