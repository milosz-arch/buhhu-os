from dataclasses import replace
import pytest
from buhhu.integrations.apollo_sent_identity import SentIdentityExpectation, observe_sent_identity

E=SentIdentityExpectation(*[str(n)*24 for n in range(1,6)],sender="owner@example.invalid",recipient="buyer@example.invalid")
RAW=b"From: owner@example.invalid\r\nTo: buyer@example.invalid\r\nMessage-ID: <fixture@example.invalid>\r\nSubject: Fixture\r\n\r\nBody"

def fixture():
 return dict(expected=E,profile=dict(id=E.user_id,team_id=E.team_id,email=E.sender),apollo_message=dict(id=E.apollo_message_id,user_id=E.user_id,email_account_id=E.email_account_id,contact_id=E.contact_id,from_email=E.sender,to_email=E.recipient,status="completed",provider_message_id="gmail-message",provider_thread_id="gmail-thread"),gmail_mailbox=E.sender,gmail_message_id="gmail-message",gmail_thread_id="gmail-thread",raw_message=RAW)

def test_identity_only_no_authority():
 r=observe_sent_identity(**fixture())
 assert r["status"]=="identity_observed"
 assert len(r["raw_sha256"])==64
 assert r["send_authorized"] is False
 assert r["inbox_placement_confirmed"] is False

@pytest.mark.parametrize("field",["id","user_id","email_account_id","contact_id","from_email","to_email","status","provider_message_id","provider_thread_id"])
def test_each_provider_binding_required(field):
 args=fixture();args["apollo_message"][field]="wrong"
 assert observe_sent_identity(**args)["status"]=="held"

@pytest.mark.parametrize("field",["id","team_id","email"])
def test_profile_bound(field):
 args=fixture();args["profile"][field]="wrong"
 assert observe_sent_identity(**args)["status"]=="held"

@pytest.mark.parametrize("raw",[RAW.replace(b"owner@",b"other@"),RAW.replace(b"buyer@",b"other@"),RAW.replace(b"Message-ID:",b"X-Message-ID:"),b"invalid",None,RAW+b"\r\n"])
def test_raw_evidence(raw):
 args=fixture();args["raw_message"]=raw
 result=observe_sent_identity(**args)
 if raw==RAW+b"\r\n":assert result["status"]=="identity_observed"
 else:assert result["status"]=="held"

def test_recipient_mailbox_cannot_supply_sender_namespace():
 args=fixture();args["gmail_mailbox"]=E.recipient
 assert observe_sent_identity(**args)["status"]=="held"

def test_email_domain_case_only():
 args=fixture();args["profile"]["email"]="owner@EXAMPLE.INVALID"
 assert observe_sent_identity(**args)["status"]=="identity_observed"
 args["profile"]["email"]="Owner@example.invalid"
 assert observe_sent_identity(**args)["status"]=="held"


@pytest.mark.parametrize('field',['provider_message_id','provider_thread_id'])
def test_absent_provider_id_is_unknown_not_contradictory(field):
 args=fixture();args['apollo_message'][field]=None
 r=observe_sent_identity(**args)
 assert r['status']=='held' and r['reason']=='provider_identity_missing'
 assert 'raw_sha256' not in r
