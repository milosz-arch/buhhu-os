"""Production finish wiring with fake HTTP and actual PostgreSQL only."""
from unittest.mock import patch
import pytest
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.apollo_finish_intents import ApolloFinishIntents
from buhhu.core import Actor,Conflict,Forbidden,InvalidInput
from buhhu.db import connect
from buhhu.integrations.apollo_sequence_stop import ApolloSequenceStop
from test_apollo_finish_intents import prepare,transport,TEAM,SEQ,CONTACT,JOB


def runtime(service):return ApolloRuntime(service,expected_email='owner@company.invalid',team_id=TEAM)


def http_calls(*,state='finished'):
    calls=[]
    def http(self,method,path,body=None):
        calls.append((method,path))
        if path=='/api/v1/users/api_profile':return dict(id='5'*24,team_id=TEAM,email='owner@company.invalid')
        if path=='/api/v1/contacts/'+CONTACT:
            return dict(contact=dict(id=CONTACT,email='buyer@company.invalid',emailer_campaign_ids=[SEQ],contact_campaign_statuses=[dict(id='status-1',emailer_campaign_id=SEQ,status=state)]))
        assert method=='POST' and path.startswith('/api/v1/emailer_campaigns/remove_or_stop_contact_ids?')
        return dict(entity_progress_job=dict(id=JOB,job_type='sequence_remove_stop_contacts',entity_ids=[CONTACT],user_id='5'*24,params=dict(sequence_ids=[SEQ],mode='mark_as_finished')))
    return calls,http


def test_runtime_single_claim_then_fixed_host_readback_without_resubmit(service,owner):
    row=prepare(service,owner);r=runtime(service);ctx=r.finish_context(owner,row['request_key'])
    assert ctx['can_request'] and not ctx['stop_confirmed']
    calls,http=http_calls()
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake-key'),patch.object(ApolloSequenceStop,'_request',http):
        sent=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')
        assert sent['status']=='requested' and not sent['stop_confirmed']
        replay=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')
        assert replay['status']=='requested'
        observed=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='observe')
    assert len([c for c in calls if c[0]=='POST'])==1
    assert calls[-2:]==[('GET','/api/v1/users/api_profile'),('GET','/api/v1/contacts/'+CONTACT)]
    assert observed['observation']['status']=='finished_observed' and observed['stop_confirmed'] is False
    assert service.get(row['task_id'])['status']=='waiting'


@pytest.mark.parametrize('case',['wrong_account','stale','non_owner','unknown_operation','observe_prepared'])
def test_rejections_happen_before_credentials_or_provider_access(service,owner,case):
    row=prepare(service,owner);r=runtime(service);ctx=r.finish_context(owner,row['request_key'])
    actor=Actor('other','human') if case=='non_owner' else owner
    if case=='wrong_account':r=ApolloRuntime(service,expected_email='other@company.invalid',team_id=TEAM)
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key:
        with pytest.raises((Forbidden,Conflict,InvalidInput)):
            r.execute_finish(actor,row['request_key'],expected_target_sha256='0'*64 if case=='stale' else ctx['target_sha256'],operation='invalid' if case=='unknown_operation' else ('observe' if case=='observe_prepared' else 'finish_once'))
    key.assert_not_called()


def test_tampered_target_is_rejected_even_with_old_persisted_hash(service,owner):
    from psycopg.types.json import Jsonb
    row=prepare(service,owner)
    with connect(service.database_url) as c:c.execute("UPDATE apollo_finish_intents SET target=jsonb_set(target,'{sequence_id}',%s) WHERE request_key=%s",(Jsonb('a'*24),row['request_key']))
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key:
        with pytest.raises(Conflict):runtime(service).finish_context(owner,row['request_key'])
    key.assert_not_called()


@pytest.mark.parametrize('state',['active','paused'])
def test_readback_does_not_promote_non_finished_state(service,owner,state):
    row=prepare(service,owner)
    ApolloFinishIntents(service,transport=transport(),enabled=True).run_once(owner,row['request_key'])
    r=runtime(service);ctx=r.finish_context(owner,row['request_key']);calls,http=http_calls(state=state)
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch.object(ApolloSequenceStop,'_request',http):
        observed=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='observe')
    assert observed['observation']['status']=='not_finished_observed' and not observed['stop_confirmed']
    assert all(method=='GET' for method,path in calls)


def test_uncertain_mutation_never_retries_and_read_failure_is_visible(service,owner):
    row=prepare(service,owner);r=runtime(service);ctx=r.finish_context(owner,row['request_key'])
    _,reads=http_calls()
    def post_fails(self,method,path,body=None):
        if method=='POST':raise OSError('PRIVATE payload')
        return reads(self,method,path,body)
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch.object(ApolloSequenceStop,'_request',post_fails):
        first=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch.object(ApolloSequenceStop,'_request',side_effect=OSError('PRIVATE payload')):
        observed=r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='observe')
    assert first['status']=='uncertain' and not first['retry_allowed']
    assert observed['observation']['status']=='unknown' and 'PRIVATE' not in str(observed)
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key:
        assert r.execute_finish(owner,row['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')['status']=='uncertain'
    key.assert_not_called()


def ready_reply(service,owner):
    from test_apollo_reply_takeover import setup_reply
    from test_apollo_recipient_policy import E,WORKSPACE_ID
    saved,t,ledger,event,preview=setup_reply(service,owner)
    ledger.take_over_reply(owner,event_key=event,expected_fingerprint=preview['fingerprint'],reason='Owner takeover fixture')
    return ApolloRuntime(service,expected_email=E.sender,team_id='5'*24,attio_workspace_id=WORKSPACE_ID),ledger,event,preview


def reply_http(*,members=None,wrong_user=False):
    from test_apollo_recipient_policy import E
    calls=[]
    def http(self,method,path,body=None):
        calls.append((method,path))
        if path=='/api/v1/users/api_profile':return dict(id='9'*24 if wrong_user else E.user_id,team_id='5'*24,email=E.sender)
        if path=='/api/v1/contacts/'+E.contact_id:
            return dict(contact=dict(id=E.contact_id,email=E.recipient,emailer_campaign_ids=[SEQ] if members is None else members,contact_campaign_statuses=[dict(id='status-1',emailer_campaign_id=SEQ,status='finished')]))
        assert method=='POST' and path.startswith('/api/v1/emailer_campaigns/remove_or_stop_contact_ids?')
        return dict(entity_progress_job=dict(id=JOB,job_type='sequence_remove_stop_contacts',entity_ids=[E.contact_id],user_id=E.user_id,params=dict(sequence_ids=[SEQ],mode='mark_as_finished')))
    return calls,http


def test_full_reply_takeover_to_verified_target_to_finish_and_readback(service,owner):
    r,ledger,event,preview=ready_reply(service,owner);calls,http=reply_http()
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch.object(ApolloSequenceStop,'_request',http):
        intent=r.prepare_reply_finish(owner,event_key=event,expected_fingerprint=preview['fingerprint'],sequence_id=SEQ,reason='Owner selected this verified sequence')
        assert all(method=='GET' for method,path in calls)
        ctx=r.finish_context(owner,intent['request_key'])
        assert ctx['source_task_id']==preview['proposal']['task_id']
        assert r.execute_finish(owner,intent['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')['status']=='requested'
        observed=r.execute_finish(owner,intent['request_key'],expected_target_sha256=ctx['target_sha256'],operation='observe')
    assert observed['observation']['status']=='finished_observed' and not observed['stop_confirmed']
    assert len([call for call in calls if call[0]=='POST'])==1


@pytest.mark.parametrize('case',['no_membership','missing_selected','wrong_user','resumed'])
def test_reply_cannot_prepare_guessed_or_stale_sequence_target(service,owner,case):
    r,ledger,event,preview=ready_reply(service,owner)
    if case=='resumed':ledger.policy.set_state(owner,'req-person-1',state='active',reason='Owner explicit resume')
    calls,http=reply_http(members=[] if case=='no_membership' else None,wrong_user=case=='wrong_user')
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake') as key,patch.object(ApolloSequenceStop,'_request',http):
        with pytest.raises((Forbidden,Conflict)):
            r.prepare_reply_finish(owner,event_key=event,expected_fingerprint=preview['fingerprint'],sequence_id='a'*24 if case=='missing_selected' else SEQ,reason='Fixture')
    assert all(method=='GET' for method,path in calls)
    if case=='wrong_user':assert calls==[('GET','/api/v1/users/api_profile')]
    if case=='resumed':key.assert_not_called()
    with connect(service.database_url) as c:assert c.execute('SELECT count(*) AS n FROM apollo_finish_intents').fetchone()['n']==0


def test_http_complete_finish_path_retains_csrf_origin_and_exact_target(service,owner):
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running,request,bootstrap
    r,ledger,event,preview=ready_reply(service,owner);calls,http=reply_http()
    server=ReviewServer(BDService(service.database_url,tasks=service),apollo_executor=r)
    with patch('buhhu.bd.apollo_runtime.load_saved_key',return_value='fake'),patch.object(ApolloSequenceStop,'_request',http):
        with running(server):
            assert request(server,path='/apollo-finishes')[0]==403
            cookie=bootstrap(server)
            lookup=dict(csrf=server.csrf_token,event_key=event,expected_fingerprint=preview['fingerprint'])
            assert request(server,'POST','/apollo-reply-sequences',data=dict(lookup,csrf='wrong'),cookie=cookie,origin=server.origin)[0]==403
            assert request(server,'POST','/apollo-reply-sequences',data=lookup,cookie=cookie,origin='https://wrong.invalid')[0]==403
            status,_,html=request(server,'POST','/apollo-reply-sequences',data=lookup,cookie=cookie,origin=server.origin)
            assert status==200 and SEQ in html
            prepare_form=dict(lookup,sequence_id=SEQ,reason='Owner reviewed exact sequence')
            status,headers,_=request(server,'POST','/apollo-reply-finish-prepare',data=prepare_form,cookie=cookie,origin=server.origin)
            assert status==303
            ctx=r.finish_context(owner,r.finish_inbox(owner)['items'][0]['request_key'])
            assert request(server,path='/apollo-finishes',cookie=cookie)[0]==200
            status,_,html=request(server,path='/apollo-finish?request_key='+ctx['request_key'],cookie=cookie)
            assert status==200 and SEQ in html and 'value="finish_once"' in html
            action=dict(csrf=server.csrf_token,request_key=ctx['request_key'],expected_target_sha256=ctx['target_sha256'],operation='finish_once')
            assert request(server,'POST','/apollo-finish-execute',data=dict(action,extra='bad'),cookie=cookie,origin=server.origin)[0]==400
            assert request(server,'POST','/apollo-finish-execute',data=dict(action,csrf='bad'),cookie=cookie,origin=server.origin)[0]==403
            assert request(server,'POST','/apollo-finish-execute',data=dict(action,expected_target_sha256='0'*64),cookie=cookie,origin=server.origin)[0]==409
            assert request(server,'POST','/apollo-finish-execute',data=action,cookie=cookie,origin=server.origin)[0]==303
            assert request(server,'POST','/apollo-finish-execute',data=action,cookie=cookie,origin=server.origin)[0]==303
            status,_,html=request(server,path='/apollo-finish?request_key='+ctx['request_key'],cookie=cookie)
            assert status==200 and 'value="finish_once"' not in html and 'value="observe"' in html
            assert request(server,'POST','/apollo-finish-execute',data=dict(action,operation='observe'),cookie=cookie,origin=server.origin)[0]==303
    assert len([call for call in calls if call[0]=='POST'])==1
