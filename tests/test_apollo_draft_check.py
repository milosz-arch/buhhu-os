from copy import deepcopy
from dataclasses import replace
import pytest
from buhhu.integrations.apollo_draft_check import DraftExpectation,check_draft
from buhhu.integrations.apollo_sequence_stop import ApolloStopError

E=DraftExpectation('1'*24,'2'*24,'3'*24,'owner@company.invalid','buyer@company.invalid','Hello','<p>Exact HTML</p>')


def payload():
    return {'emailer_message':dict(id='4'*24,status='drafted',user_id=E.user_id,email_account_id=E.email_account_id,
        contact_id=E.contact_id,from_email=E.sender,to_email=E.recipient,subject=E.subject,body_html=E.body_html,
        recipients=[{'email':E.recipient,'recipient_type_cd':'to','contact_id':E.contact_id}],
        cc_emails=[],bcc_emails=[],attachment_ids=[],enable_tracking=False,click_tracking_enabled=False,open_tracking_enabled=False)}


def test_exact_snapshot_matches_without_granting_send_or_mutating_input():
    p=payload();before=deepcopy(p);r=check_draft(p,expected=E)
    assert r['status']=='snapshot_matches' and len(r['snapshot_sha256'])==64
    assert r['send_authorized'] is False and p==before
    assert E.body_html not in str(r) and E.recipient not in str(r)


@pytest.mark.parametrize('field,value',[
 ('status','scheduled'),('status','completed'),('id','bad'),('user_id','9'*24),('email_account_id','9'*24),('contact_id','9'*24),
 ('subject','Hello '),('body_html','<p>Exact HTML</p>\n'),('from_email','OWNER@company.invalid'),
 ('to_email','other@company.invalid'),('cc_emails',['hidden@company.invalid']),('bcc_emails',['hidden@company.invalid']),
 ('attachment_ids',['9'*24]),('recipients',[]),('enable_tracking',True),('open_tracking_enabled',0),
 ('send_from',{'email':'other@company.invalid','user_id':E.user_id})])
def test_mismatch_is_held_without_leaking_fields(field,value):
    p=payload();p['emailer_message'][field]=value;r=check_draft(p,expected=E)
    assert r['status']=='held' and not r['send_authorized'] and r['snapshot_sha256'] is None


@pytest.mark.parametrize('field',['recipients','cc_emails','bcc_emails','attachment_ids','body_html','click_tracking_enabled'])
def test_missing_evidence_is_held(field):
    p=payload();del p['emailer_message'][field]
    assert check_draft(p,expected=E)['status']=='held'


def test_extra_recipient_and_wrong_role_are_held():
    p=payload();p['emailer_message']['recipients'].append({'email':'extra@company.invalid','recipient_type_cd':'bcc'})
    assert check_draft(p,expected=E)['status']=='held'
    p=payload();p['emailer_message']['recipients'][0]['recipient_type_cd']='cc'
    assert check_draft(p,expected=E)['status']=='held'


def test_domain_case_only_can_match():
    p=payload();p['emailer_message']['to_email']='buyer@COMPANY.INVALID'
    assert check_draft(p,expected=E)['status']=='snapshot_matches'


@pytest.mark.parametrize('changes',[{'subject':'bad\nsubject'},{'user_id':'bad'},{'tracking_enabled':1},{'body_html':''}])
def test_invalid_expectation_is_rejected(changes):
    with pytest.raises(ApolloStopError):replace(E,**changes)



def test_optional_nested_sender_identity_still_requires_top_level_identity():
    p=payload();p['emailer_message']['send_from']={'email':E.sender,'user_id':None}
    assert check_draft(p,expected=E)['status']=='snapshot_matches'
    p['emailer_message']['user_id']='9'*24
    assert check_draft(p,expected=E)['status']=='held'


def test_null_tracking_is_exact_unknown_not_silently_false():
    p=payload();p['emailer_message']['click_tracking_enabled']=None;p['emailer_message']['open_tracking_enabled']=None
    assert check_draft(p,expected=E)['status']=='held'
    expected=replace(E,click_tracking_enabled=None,open_tracking_enabled=None)
    r=check_draft(p,expected=expected)
    assert r['status']=='snapshot_matches' and r['secondary_tracking_known'] is False and not r['send_authorized']
    del p['emailer_message']['open_tracking_enabled']
    assert check_draft(p,expected=expected)['status']=='held'


def test_appendment_not_in_reviewed_body_is_held():
    p=payload();p['emailer_message']['appendment_html']='<p>Unreviewed signature</p>'
    assert check_draft(p,expected=E)['status']=='held'
