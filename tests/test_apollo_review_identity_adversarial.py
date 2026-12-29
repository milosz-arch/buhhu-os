"""Adversarial and security test suite for ApolloReviewIdentityStore.

Probes concurrent Gmail message binding races, audit insertion failure rollbacks,
bound vs unbound collision holding, volume scaling limits (>1000 unrelated vs >1000 matching),
corrupted ledger/hash fault injection, unverified Attio context drift, envelope spoofing,
and idempotency of exact replaying.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch, Mock
import base64
import json
from copy import deepcopy
from uuid import uuid4
from psycopg.types.json import Jsonb
from buhhu.bd.service import digest
import pytest

from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.bd.apollo_review_identity import ApolloReviewIdentityStore
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.inbound_store import InboundStore
from test_apollo_recipient_policy import context, WORKSPACE_ID, E
from test_apollo_draft_reviews import payload
from test_apollo_review_identity import evidence, fixture, inbound, second_review


def test_two_completed_reviews_binding_same_gmail_message_concurrently_accepts_one(service, owner):
    """Probes Priority 1: concurrent attempts to record the exact same Gmail message ID for two different reviews."""
    saved1, t1, ledger = fixture(service, owner)
    
    saved2 = second_review(service, owner, saved1, t1, bound=True)
    
    gmail_msg_id = "gmail-shared-msg-id"
    ev1 = evidence(mid=saved1["snapshot"]["apollo_message_id"], gmail=gmail_msg_id)
    ev2 = evidence(mid=saved2["snapshot"]["apollo_message_id"], gmail=gmail_msg_id)

    gate = Barrier(2)
    def record_rev(rev_id, ev):
        gate.wait(timeout=5)
        try:
            return ledger.record(owner, rev_id, expected_digest=saved1["digest"] if rev_id == saved1["review_id"] else saved2["digest"], **ev)
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(record_rev, saved1["review_id"], ev1)
        f2 = pool.submit(record_rev, saved2["review_id"], ev2)
        results = [f1.result(timeout=15), f2.result(timeout=15)]

    assert "conflict" in results
    assert sum(isinstance(r, dict) for r in results)==1
    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_review_identities").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_review_identity_observed'").fetchone()['n']==1


def test_audit_failure_rolls_back_identity_record_and_clean_retry_works(service, owner):
    """Probes Priority 2: audit insertion failure rolls back the identity row; a clean retry succeeds."""
    saved, t, ledger = fixture(service, owner)
    ev = evidence()

    original_event = TaskService._event
    def fail_event(self, conn, actor, kind, *args, **kwargs):
        if kind == "apollo_review_identity_observed":
            raise RuntimeError("Forced identity audit failure")
        return original_event(self, conn, actor, kind, *args, **kwargs)

    with patch.object(TaskService, "_event", fail_event):
        with pytest.raises(RuntimeError):
            ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **ev)

    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_review_identities").fetchone()["n"] == 0

    res = ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **ev)
    assert res["status"] == "identity_observed"
    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_review_identities").fetchone()["n"] == 1


def test_matching_bound_plus_unbound_identity_remains_held(service, owner):
    """Probes Priority 3: multiple matching identities where one is bound and one is unbound remain held."""
    saved, t, ledger = fixture(service, owner, bound=True)
    ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **evidence(mid=saved["snapshot"]["apollo_message_id"], gmail="gmail-msg-bound"))

    other = second_review(service, owner, saved, t, bound=False)
    ledger.record(owner, other["review_id"], expected_digest=other["digest"], **evidence(mid="6" * 24, gmail="gmail-msg-unbound"))

    event = inbound(service, owner)
    result = ledger.route_reply(owner, event_key=event)
    assert result["route"]["status"] == "held"
    assert result["route"]["reason"] == "verified_recipient_context_missing"
    assert result["person_sync_key"] is None and not result["stop_requested"]


@pytest.mark.parametrize('matching',[False,True])
def test_volume_scaling_selects_matching_history_before_bounded_decode(service, owner, matching):
    """Volume-only SQL fixture: not a claim of service-authorized historical sends.

    Distinct review/provider/Gmail IDs satisfy all schema constraints. For the
    matching-limit case contexts intentionally need not be fabricated: the cap
    must hold before any recipient context is considered.
    """
    saved,t,ledger=fixture(service,owner)
    recorded=ledger.record(owner,saved['review_id'],expected_digest=saved['digest'],**evidence())
    source=ApolloDraftReviews(service).get(owner,saved['review_id'])['source_task_id']
    reviews=[];identities=[]
    for i in range(1005):
        rid=uuid4();mid=f'{i+100:024x}';snap=deepcopy(saved['snapshot']);snap['apollo_message_id']=mid
        proof=deepcopy(recorded);proof['apollo_message_id']=mid;proof['gmail_message_id']=f'history-{i}'
        if not matching:
            proof['gmail_thread_id']=f'unrelated-thread-{i}'
            proof['rfc_message_id']=f'<history-{i}@example.invalid>'
        reviews.append((rid,source,Jsonb(snap),digest(snap)))
        identities.append((rid,digest(snap),E.sender,proof['gmail_message_id'],mid,Jsonb(proof),digest(proof)))
    with connect(service.database_url) as c:
        with c.cursor() as cursor:
            cursor.executemany('INSERT INTO apollo_draft_reviews(id,source_task_id,snapshot,digest) VALUES(%s,%s,%s,%s)',reviews)
            cursor.executemany("INSERT INTO apollo_review_identities(review_id,review_digest,mailbox_id,gmail_message_id,apollo_message_id,evidence,evidence_sha256,proof_kind) VALUES(%s,%s,%s,%s,%s,%s,%s,'fixed_host_read')",identities)
        assert c.execute('SELECT count(*) AS n FROM apollo_review_identities').fetchone()['n']==1006
    t.reset_mock()
    result=ledger.route_reply(owner,event_key=inbound(service,owner))
    if matching:
        assert result['route']['status']=='held' and result['route']['reason']=='identity_index_limit'
        assert result['person_sync_key'] is None
    else:
        assert result['route']['status']=='candidate' and result['person_sync_key']=='req-person-1'
    assert result['routing_namespace']=='apollo_review_attio'
    assert not result['business_processed'] and not result['stop_requested'] and not result['sender_authenticated']
    t.send_now.assert_not_called();t.read_draft.assert_not_called()


@pytest.mark.parametrize('fault',['raw_hash','ledger_evidence','snapshot'])
def test_corrupted_matching_ledger_evidence_snapshot_or_raw_hash_held(service, owner, fault):
    """Probes Priority 5: corrupted ledger evidence/snapshot or stored RAW hash fails closed to held."""
    saved, t, ledger = fixture(service, owner)
    ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **evidence())

    event = inbound(service, owner)

    with connect(service.database_url) as c:
        if fault=='raw_hash':
            c.execute("UPDATE inbound_messages SET raw_sha256=%s WHERE event_key=%s", ('0'*64,event))
        elif fault=='ledger_evidence':
            c.execute("UPDATE apollo_review_identities SET evidence=jsonb_set(evidence,'{raw_sha256}',%s) WHERE review_id=%s",(Jsonb('0'*64),saved['review_id']))
        else:
            c.execute("UPDATE apollo_draft_reviews SET snapshot=jsonb_set(snapshot,'{expectation,subject}',%s) WHERE id=%s",(Jsonb('Corrupted fixture'),saved['review_id']))

    result = ledger.route_reply(owner, event_key=event)
    assert result["route"]["reason"] == ("inbound_integrity_mismatch" if fault=="raw_hash" else "identity_ledger_integrity_mismatch")
    assert result["person_sync_key"] is None


def test_changed_or_unverified_attio_context_remains_held_with_no_mutations(service, owner):
    """Probes Priority 6: drifted or unverified Attio receipt context holds routing with zero side effects."""
    saved, t, ledger = fixture(service, owner)
    ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **evidence())

    with connect(service.database_url) as c:
        c.execute("UPDATE attio_sync_intents SET receipt = jsonb_set(receipt, '{record_id}', %s::jsonb) WHERE request_key='req-person-1'", (json.dumps("00000000-0000-4000-8000-000000000099"),))

    event = inbound(service, owner)
    result = ledger.route_reply(owner, event_key=event)
    assert result["route"]["status"] == "held"
    assert result["person_sync_key"] is None
    assert not result["stop_requested"] and not result["business_processed"]


def test_wrong_envelope_sender_or_conflicting_content_held(service, owner):
    """Probes Priority 7: wrong envelope sender or references never gain stop authority."""
    saved, t, ledger = fixture(service, owner)
    ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **evidence())

    event = inbound(service, owner, sender="attacker@evil.invalid", refs="<unrelated@example.invalid>")
    result = ledger.route_reply(owner, event_key=event)
    assert result["route"]["status"] != "candidate"
    assert result["person_sync_key"] is None
    assert not result["stop_requested"]


def test_replaying_exact_record_is_idempotent(service, owner):
    """Probes Priority 8: replaying the exact record operation is fully idempotent; modification is prohibited."""
    saved, t, ledger = fixture(service, owner)
    ev = evidence()
    
    first = ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **ev)
    second = ledger.record(owner, saved["review_id"], expected_digest=saved["digest"], **ev)
    assert first == second

    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_review_identities").fetchone()["n"] == 1



def test_changed_provenance_cannot_rewrite_observed_identity(service,owner):
    saved,t,ledger=fixture(service,owner)
    ledger.record(owner,saved['review_id'],expected_digest=saved['digest'],**evidence())
    changed=evidence();changed['proof_kind']='owner_diagnostic'
    with pytest.raises(Conflict):ledger.record(owner,saved['review_id'],expected_digest=saved['digest'],**changed)
    with connect(service.database_url) as c:
        assert c.execute('SELECT proof_kind FROM apollo_review_identities').fetchone()['proof_kind']=='fixed_host_read'
        assert c.execute("SELECT count(*) AS n FROM audit_events WHERE kind='apollo_review_identity_observed'").fetchone()['n']==1
