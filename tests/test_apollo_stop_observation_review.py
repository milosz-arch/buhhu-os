"""Independent conservative provider-observation regressions."""
import pytest
from buhhu.integrations.apollo_stop_observation import observe_sequence_finish
from test_apollo_stop_observation import CID,SEQ_ID,EMAIL,_make_payload


def observe(records,**extra):
    return observe_sequence_finish(_make_payload(statuses=records,extra=extra),expected_contact_id=CID,expected_contact_email=EMAIL,expected_sequence_id=SEQ_ID)


def entry(**changes):
    return {'id':'record-1','emailer_campaign_id':SEQ_ID,'status':'finished',**changes}


@pytest.mark.parametrize('status',[' finished ','FINISHED','finished\n','finished\x00'])
def test_only_exact_documented_status_is_accepted(status):
    assert observe([entry(status=status)])['status']=='unknown'


@pytest.mark.parametrize('bad',[None,True,[],{},'', 'x'*2049])
def test_missing_or_invalid_membership_record_id_cannot_prove_finished(bad):
    assert observe([entry(id=bad)])['status']=='unknown'


def test_different_oversized_ids_do_not_collapse_to_identical_record():
    assert observe([entry(id='a'*2049),entry(id='b'*2049)])['status']!='finished_observed'


def test_malformed_optional_membership_collection_is_not_silently_trusted():
    assert observe([entry()],emailer_campaign_ids='not-a-list')['status']=='unknown'


def test_exact_duplicate_is_idempotent_but_distinct_ids_are_ambiguous():
    assert observe([entry(),entry()])['status']=='finished_observed'
    assert observe([entry(),entry(id='record-2')])['status']=='ambiguous'


def test_job_and_missing_membership_do_not_prove_finish():
    payload={'entity_progress_job':{'progress':100,'api_key':'SECRET'},'success':True}
    result=observe_sequence_finish(payload,expected_contact_id=CID,expected_contact_email=EMAIL,expected_sequence_id=SEQ_ID)
    assert result['status']=='unknown' and 'SECRET' not in str(result)
