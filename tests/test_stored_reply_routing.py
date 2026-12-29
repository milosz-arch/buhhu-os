"""Real PostgreSQL evidence-to-routing proposal; no business state changes."""
import base64
from unittest.mock import patch
import pytest
from buhhu.bd.inbound_store import InboundStore
from buhhu.core import Actor,Forbidden
from buhhu.db import connect
from buhhu.integrations.reply_routing import RoutingInputError
from test_reply_routing import _make_entry


def raw_response(body=b'Hello',broken=False):
    raw=b'From: buyer@kestrel.example.invalid\r\nIn-Reply-To: <outbound-01@example.invalid>\r\nSubject: fixture\r\n'
    if broken:raw+=b'Subject: duplicate\r\n'
    return {'id':'fake-reply','threadId':'th_12345','raw':base64.urlsafe_b64encode(raw+b'\r\n'+body).decode()}


def stage(service,owner,**kwargs):
    result=InboundStore(service).ingest_gmail_batch(owner,mailbox_id='mb_primary',responses=[raw_response(**kwargs)])
    return (result.inserted_keys+result.rejected_keys)[0]


def test_stored_evidence_routes_without_completing_task_or_creating_approval(service,owner):
    key=stage(service,owner)
    result=InboundStore(service).propose_reply_route(owner,event_key=key,outbound_index=[_make_entry()])
    assert result['route']['status']=='candidate'
    assert result['route']['candidates'][0]['message_id']==_make_entry()['message_id']
    assert result['business_processed'] is result['stop_requested'] is False
    with connect(service.database_url) as c:
        assert c.execute('SELECT status FROM tasks WHERE id=%s',(result['task_id'],)).fetchone()['status']=='inbox'
        assert c.execute('SELECT count(*) AS n FROM bd_approvals').fetchone()['n']==0
        assert c.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n']==0


def test_provider_conflict_never_chooses_original_variant(service,owner):
    key=stage(service,owner)
    InboundStore(service).ingest_gmail_batch(owner,mailbox_id='mb_primary',responses=[raw_response(body=b'Changed')])
    with patch('buhhu.bd.inbound_store.propose_reply_route') as matcher:
        result=InboundStore(service).propose_reply_route(owner,event_key=key,outbound_index=[_make_entry()])
        assert result['route']['reason']=='unresolved_provider_content_conflict'
        matcher.assert_not_called()


def test_stored_parse_rejection_never_becomes_a_candidate(service,owner):
    key=stage(service,owner,broken=True)
    with patch('buhhu.bd.inbound_store.propose_reply_route') as matcher:
        assert InboundStore(service).propose_reply_route(owner,event_key=key,outbound_index=[])['route']['reason']=='stored_parse_rejection'
        matcher.assert_not_called()


def test_unknown_outbound_index_remains_unmatched(service,owner):
    key=stage(service,owner)
    result=InboundStore(service).propose_reply_route(owner,event_key=key,outbound_index=[])
    assert result['route']['status']=='unmatched'
    assert not result['business_processed']


def test_wrong_owner_or_key_fails_before_database_access(service):
    with patch('buhhu.bd.inbound_store.connect') as db:
        with pytest.raises(Forbidden):InboundStore(service).propose_reply_route(Actor('other','human'),event_key='gmail-inbound:'+'a'*64,outbound_index=[])
        db.assert_not_called()
    with patch('buhhu.bd.inbound_store.connect') as db:
        with pytest.raises(RoutingInputError):InboundStore(service).propose_reply_route(Actor(service.owner_id,'human'),event_key='bad-key',outbound_index=[])
        db.assert_not_called()


def test_missing_event_does_not_fabricate_a_task(service,owner):
    with pytest.raises(RoutingInputError,match='ERR_STAGED_EVENT_NOT_FOUND'):
        InboundStore(service).propose_reply_route(owner,event_key='gmail-inbound:'+'a'*64,outbound_index=[])
