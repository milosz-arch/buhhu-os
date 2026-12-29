"""Explicit owner command joins real review routing and existing local control."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import base64
import pytest
from buhhu.core import Actor,Conflict,Forbidden,TaskService
from buhhu.db import connect
from buhhu.bd.apollo_runtime import ApolloRuntime
from test_apollo_review_identity import fixture,record,inbound
from test_apollo_recipient_policy import E,WORKSPACE_ID


def setup_reply(service,owner,*,bound=True,sender=None):
    saved,t,ledger=fixture(service,owner,bound=bound)
    record(ledger,owner,saved)
    event=inbound(service,owner,**({'sender':sender} if sender else {}))
    preview=ledger.preview_takeover(owner,event_key=event)
    t.reset_mock()
    return saved,t,ledger,event,preview


def test_owner_takeover_blocks_new_sends_without_claiming_provider_stop(service,owner):
    saved,t,ledger,event,preview=setup_reply(service,owner)
    assert preview['available']
    runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
    with patch('buhhu.bd.apollo_runtime.load_saved_key',side_effect=AssertionError('No provider access')):
        result=runtime.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Owner takes conversation')
        assert result==dict(recorded=True,already_recorded=False,state_at_decision='human_owned',provider_stop_confirmed=False)
        status=runtime.recipient_status(owner,saved['review_id'])
    assert status['eligible'] is False and status['reason']=='conversation_stopped'
    t.send_now.assert_not_called();t.read_draft.assert_not_called()
    with connect(service.database_url) as c:
        assert c.execute('SELECT state,suppressed FROM apollo_recipient_controls').fetchone()==dict(state='human_owned',suppressed=False)
        assert c.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n']==0
        assert c.execute('SELECT count(*) AS n FROM bd_messages').fetchone()['n']==0


@pytest.mark.parametrize('case',['unbound','wrong_sender','stale'])
def test_held_or_stale_reply_cannot_mutate_recipient(service,owner,case):
    saved,t,ledger,event,preview=setup_reply(service,owner,bound=case!='unbound',sender='wrong@company.invalid' if case=='wrong_sender' else None)
    fingerprint='0'*64 if case=='stale' else preview['fingerprint']
    with pytest.raises((Forbidden,Conflict)):
        ledger.take_over_reply(owner,event_key=event,expected_fingerprint=fingerprint,reason='Fixture')
    with connect(service.database_url) as c:
        assert c.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state']=='active'
        assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_reply_human_takeover'").fetchone()['n']==0
    t.send_now.assert_not_called()


def test_content_conflict_after_preview_is_rechecked_before_takeover(service,owner):
    from buhhu.bd.inbound_store import InboundStore
    saved,t,ledger,event,preview=setup_reply(service,owner)
    InboundStore(service).ingest_gmail_batch(owner,mailbox_id=E.sender,responses=[dict(id='reply-id',threadId='gmail-thread',raw=base64.urlsafe_b64encode(b'From: wrong@company.invalid\r\n\r\nChanged').decode())])
    with pytest.raises(Conflict):ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Fixture')
    with connect(service.database_url) as c:assert c.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state']=='active'


def test_audit_failure_rolls_back_local_control_and_receipt(service,owner):
    saved,t,ledger,event,preview=setup_reply(service,owner)
    original=TaskService._event;seen=[]
    def fail(self,conn,actor,kind,*args,**kwargs):
        if kind=='apollo_reply_human_takeover':seen.append(True);raise RuntimeError('Audit unavailable')
        return original(self,conn,actor,kind,*args,**kwargs)
    with patch.object(TaskService,'_event',fail):
        with pytest.raises(RuntimeError):ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Fixture')
    assert seen==[True]
    with connect(service.database_url) as c:
        assert c.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state']=='active'
        assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_reply_human_takeover'").fetchone()['n']==0
    assert ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Clean retry')['recorded']


def test_concurrent_replay_records_once_and_never_reapplies_after_manual_resume(service,owner):
    saved,t,ledger,event,preview=setup_reply(service,owner);gate=Barrier(2)
    def work():
        gate.wait(timeout=5)
        return ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Fixture')
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(work) for _ in range(2)]
        results=[f.result(timeout=15) for f in futures]
    assert sorted(r['already_recorded'] for r in results)==[False,True]
    ledger.policy.set_state(owner,'req-person-1',state='active',reason='Separate explicit owner resume')
    replay=ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Replay')
    assert replay['already_recorded'] and replay['state_at_decision']=='human_owned'
    with connect(service.database_url) as c:
        assert c.execute('SELECT state FROM apollo_recipient_controls').fetchone()['state']=='active'
        assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_reply_human_takeover'").fetchone()['n']==1
    t.send_now.assert_not_called()


def test_non_owner_cannot_preview_or_take_over(service,owner):
    saved,t,ledger,event,preview=setup_reply(service,owner)
    stranger=Actor('other','human')
    with pytest.raises(Forbidden):ledger.preview_takeover(stranger,event_key=event)
    with pytest.raises(Forbidden):ledger.take_over_reply(stranger,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Fixture')


def test_http_takeover_uses_session_csrf_origin_and_exact_fields(service,owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running,request,bootstrap
    saved,t,ledger,event,preview=setup_reply(service,owner)
    runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
    server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
    form=dict(csrf=server.csrf_token,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Owner takeover')
    with patch('buhhu.bd.apollo_runtime.load_saved_key',side_effect=AssertionError('No provider access')):
        with running(server):
            assert request(server,path='/apollo-replies')[0]==403
            cookie=bootstrap(server)
            status,_,html=request(server,path='/apollo-replies',cookie=cookie)
            assert status==200 and ('event_key='+event.replace(':','%3A')) in html
            status,_,html=request(server,path='/apollo-reply?event_key='+event,cookie=cookie)
            assert status==200 and 'Przejmuję rozmowę' in html and 'Hello' in html
            assert request(server,'POST','/apollo-reply-takeover',data=dict(form,csrf='wrong'),cookie=cookie,origin=server.origin)[0]==403
            assert request(server,'POST','/apollo-reply-takeover',data=form,cookie=cookie,origin='https://wrong.invalid')[0]==403
            assert request(server,'POST','/apollo-reply-takeover',data=dict(form,extra='unexpected'),cookie=cookie,origin=server.origin)[0]==400
            assert request(server,'POST','/apollo-reply-takeover',data=form,cookie=cookie,origin=server.origin)[0]==303
            status,_,html=request(server,path='/apollo-reply?event_key='+event,cookie=cookie)
            assert status==200 and 'Zapisano wcześniejsze przejęcie' in html and 'action="/apollo-reply-takeover"' not in html
            assert 'action="/apollo-reply-sequences"' in html
    t.send_now.assert_not_called()


def test_http_reply_escapes_untrusted_content_and_hides_action_when_context_missing(service,owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running,request,bootstrap
    saved,t,ledger,event,preview=setup_reply(service,owner,bound=False)
    runtime=ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID)
    server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=runtime)
    with running(server):
        cookie=bootstrap(server)
        status,_,html=request(server,path='/apollo-reply?event_key='+event,cookie=cookie)
        assert status==200 and 'nie ma zweryfikowanego powiązania' in html and '<button>' not in html
    from buhhu.bd.review_server import render_apollo_reply
    preview['message']['body']='<script>attack</script>'
    html=render_apollo_reply(preview,'fixture-token')
    assert '<script>attack</script>' not in html and '&lt;script&gt;attack&lt;/script&gt;' in html


def test_takeover_during_fresh_draft_read_holds_other_send_for_same_contact(service,owner):
    from datetime import datetime,timedelta,timezone
    from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
    from buhhu.bd.apollo_send_grants import ApolloSendGrants
    from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
    from test_apollo_draft_check import payload
    saved,t,ledger,event,preview=setup_reply(service,owner)
    source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
    body=payload();body['emailer_message']['id']='6'*24
    other=ApolloDraftReviews(service).prepare(owner,source_task_id=source,expected=E,provider_draft=body)
    ApolloDraftReviews(service).decide(owner,other['review_id'],expected_digest=other['digest'],decision='approve',reason='Fixture')
    ApolloSendGrants(service).grant(owner,other['review_id'],expected_digest=other['digest'],expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
    ledger.policy.bind_review(owner,other['review_id'],person_sync_key='req-person-1',expected_digest=other['digest'],reason='Fixture')
    def on_read(*args,**kwargs):
        ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Owner takes conversation while draft is read')
        return body
    t.read_draft.side_effect=on_read
    result=ApolloSendAttempts(service,transport=t,enabled=True,send_policy=ledger.policy).run_once(owner,other['review_id'],expected_digest=other['digest'])
    assert result['status']=='held'
    t.send_now.assert_not_called()
