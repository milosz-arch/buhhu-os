"""Mock provider-only finish requests; never touch live contacts/sequences."""
import json
from urllib.parse import parse_qs,urlsplit
from unittest.mock import Mock,patch
import pytest
from buhhu.integrations.apollo_sequence_stop import ApolloSequenceStop,ApolloStopError

TEAM='1'*24;USER='2'*24;CONTACT='3'*24;SEQUENCE='4'*24;JOB='5'*24

def client(enabled=True):
    return ApolloSequenceStop('fictional-key',expected_account_email='owner@company.invalid',expected_team_id=TEAM,allow_requests=enabled)

def profile(): return {'team_id':TEAM,'id':USER,'email':'owner@company.invalid'}
def contact(): return {'contact':{'id':CONTACT,'email':'buyer@company.invalid','emailer_campaign_ids':[SEQUENCE]}}
def job(): return {'entity_progress_job':{'id':JOB,'job_type':'sequence_remove_stop_contacts','user_id':USER,'entity_ids':[CONTACT],'params':{'sequence_ids':[SEQUENCE],'mode':'mark_as_finished','api_key':'provider-might-echo-secret'}}}

def request(c):return c.request_finish(sequence_id=SEQUENCE,contact_id=CONTACT,expected_contact_email='buyer@company.invalid')

def response(data,status=200):
    r=Mock(status=status);r.read.return_value=json.dumps(data).encode();return r


def test_disabled_by_default_never_connects():
    c=ApolloSequenceStop('fictional-key',expected_account_email='owner@company.invalid',expected_team_id=TEAM)
    with patch('buhhu.integrations.apollo_sequence_stop.http.client.HTTPSConnection') as wire:
        with pytest.raises(ApolloStopError,match='requests_disabled'):request(c)
        wire.assert_not_called()


def test_exact_binding_and_receipt_is_requested_not_confirmed():
    with patch('buhhu.integrations.apollo_sequence_stop.http.client.HTTPSConnection') as wire:
        wire.return_value.getresponse.side_effect=[response(profile()),response(contact()),response(job())]
        result=request(client())
        calls=wire.return_value.request.call_args_list
        assert [call.args[0] for call in calls]==['GET','GET','POST']
        url=calls[-1].args[1]
        assert parse_qs(urlsplit(url).query)=={'emailer_campaign_ids[]':[SEQUENCE],'contact_ids[]':[CONTACT],'mode':['mark_as_finished']}
        assert all(call.kwargs['headers']['x-api-key']=='fictional-key' for call in calls)
        assert 'fictional-key' not in url
        assert result.outcome=='requested' and result.job_id==JOB
        assert result.stop_confirmed is result.retry_allowed is False
        assert 'provider-might-echo-secret' not in repr(result)


@pytest.mark.parametrize('section,value',[('team_id','a'*24),('email','other@company.invalid'),('id','invalid')])
def test_wrong_account_cannot_read_contact_or_mutate(section,value):
    p=profile();p[section]=value
    with patch.object(ApolloSequenceStop,'_request',return_value=p) as wire:
        with pytest.raises(ApolloStopError):request(client())
        assert wire.call_count==1


@pytest.mark.parametrize('field,value',[('id','a'*24),('email','other@company.invalid'),('email','Buyer@company.invalid'),('emailer_campaign_ids',[]),('emailer_campaign_ids',None),('emailer_campaign_ids',[True])])
def test_wrong_contact_or_unverified_membership_cannot_mutate(field,value):
    c=contact();c['contact'][field]=value
    with patch.object(ApolloSequenceStop,'_request',side_effect=[profile(),c]) as wire:
        with pytest.raises(ApolloStopError):request(client())
        assert wire.call_count==2


@pytest.mark.parametrize('bad',[{}, {'entity_progress_job':{}}, {'entity_progress_job':{'id':JOB,'user_id':USER,'job_type':'other','entity_ids':[CONTACT]}}])
def test_unverified_mutation_receipt_requires_reconciliation(bad):
    with patch.object(ApolloSequenceStop,'_request',side_effect=[profile(),contact(),bad]) as wire:
        result=request(client())
        assert result.outcome=='uncertain' and result.stop_confirmed is False
        assert wire.call_count==3


def test_job_progress_does_not_count_as_final_contact_status():
    j=job();j['entity_progress_job']['progress']=100
    with patch.object(ApolloSequenceStop,'_request',side_effect=[profile(),contact(),j]):
        assert request(client()).stop_confirmed is False


@pytest.mark.parametrize('failure',['connection_failed','rate_limited','forbidden','provider_error'])
def test_mutation_errors_never_autoretry(failure):
    with patch.object(ApolloSequenceStop,'_request',side_effect=[profile(),contact(),ApolloStopError(failure)]) as wire:
        result=request(client())
        assert result.outcome=='uncertain' and result.retry_allowed is False
        assert wire.call_count==3


@pytest.mark.parametrize('bad',['../other','a'*25,'a'*23,'A'*24,True,None])
def test_invalid_ids_fail_before_any_network(bad):
    with patch.object(ApolloSequenceStop,'_request') as wire:
        with pytest.raises(ApolloStopError):client().request_finish(sequence_id=bad,contact_id=CONTACT,expected_contact_email='buyer@company.invalid')
        wire.assert_not_called()


def test_http_has_fixed_host_timeout_and_closes():
    with patch('buhhu.integrations.apollo_sequence_stop.http.client.HTTPSConnection') as wire:
        wire.return_value.getresponse.return_value=response(profile())
        assert client()._request('GET','/api/v1/users/api_profile')==profile()
        wire.assert_called_once_with('api.apollo.io',timeout=10)
        wire.return_value.close.assert_called_once()


def test_duplicate_json_and_oversized_response_are_rejected():
    for data in (b'{"id":1,"id":2}',b'x'*1048577):
        with patch('buhhu.integrations.apollo_sequence_stop.http.client.HTTPSConnection') as wire:
            wire.return_value.getresponse.return_value=Mock(status=200,read=Mock(return_value=data))
            with pytest.raises(ApolloStopError):client()._request('GET','/api/v1/users/api_profile')
            wire.return_value.close.assert_called_once()

@pytest.mark.parametrize('field,value',[('id','bad'),('user_id','a'*24),('entity_ids',[CONTACT,'a'*24]),('params',{'sequence_ids':['a'*24],'mode':'mark_as_finished'}),('params',{'sequence_ids':[SEQUENCE],'mode':'remove'})])
def test_job_target_or_operation_mismatch_never_confirms_stop(field,value):
    data=job();data['entity_progress_job'][field]=value
    with patch.object(ApolloSequenceStop,'_request',side_effect=[profile(),contact(),data]):
        result=request(client())
        assert result.outcome=='uncertain' and result.job_id is None


def test_read_failure_never_reaches_mutation():
    with patch.object(ApolloSequenceStop,'_request',side_effect=ApolloStopError('forbidden')) as wire:
        with pytest.raises(ApolloStopError,match='forbidden'):request(client())
        assert wire.call_count==1


@pytest.mark.parametrize('email',['OWNER@company.invalid','owner+alias@company.invalid','owner@company.invalid\n'])
def test_account_identity_never_normalizes_local_part_or_controls(email):
    p=profile();p['email']=email
    with patch.object(ApolloSequenceStop,'_request',return_value=p) as wire:
        with pytest.raises(ApolloStopError):request(client())
        assert wire.call_count==1


def test_account_domain_case_is_accepted():
    p=profile();p['email']='owner@COMPANY.INVALID'
    with patch.object(ApolloSequenceStop,'_request',side_effect=[p,contact(),job()]):
        assert request(client()).outcome=='requested'
