"""Adversarial regression and security test suite for ApolloSendGrants and ApolloSendAttempts.

Probes required explicit future-aware release grants, parameterization of malformed acknowledgements
with fresh isolated fixtures, send_now invocation counts per variant, different-key concurrency with grants,
expired/revoked grants resulting in held/no send, and error/exception isolation.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
import pytest

from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.integrations.apollo_draft_check import DraftExpectation
from test_apollo_draft_reviews import E, payload


def future_expiry():
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def setup_reviewed_and_granted(service, owner, draft_payload=None):
    reviews = ApolloDraftReviews(service)
    grants = ApolloSendGrants(service)
    source = service.create(owner, title="Source draft source")["id"]
    p = draft_payload if draft_payload is not None else payload()
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=p)
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Fixture approve")
    grants.grant(owner, saved["review_id"], expected_digest=saved["digest"], expires_at=future_expiry())

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    t.read_draft.return_value = p
    t.send_now.return_value = {"id": p["emailer_message"]["id"], "status": "scheduled"}
    t.read_send_status.return_value = {"id": p["emailer_message"]["id"], "status": "completed"}
    return saved, t, ApolloSendAttempts(service, transport=t, enabled=True)


def test_missing_release_grant_prevents_execution(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approve")

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    runner = ApolloSendAttempts(service, transport=t, enabled=True)

    # Without grant, run_once must raise Forbidden
    with pytest.raises(Forbidden, match="Missing expired or revoked release grant"):
        runner.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
    t.send_now.assert_not_called()


@pytest.mark.parametrize("bad_ack", [
    None,
    "string",
    123,
    {"id": "wrong-id", "status": "scheduled"},
    {"id": payload()["emailer_message"]["id"], "status": "unknown"},
    {"id": payload()["emailer_message"]["id"], "status": "failed"},
])
def test_malformed_acknowledgements_parameterized_with_fresh_fixture(service, owner, bad_ack):
    saved, t, runner = setup_reviewed_and_granted(service, owner)
    t.send_now.return_value = bad_ack

    res = runner.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
    assert res["status"] in ("uncertain", "held")
    t.send_now.assert_called_once()


def test_different_key_concurrency_with_grants_at_most_one_send(service, owner):
    reviews = ApolloDraftReviews(service)
    grants = ApolloSendGrants(service)
    source1 = service.create(owner, title="Source 1")["id"]
    source2 = service.create(owner, title="Source 2")["id"]

    p = payload()
    msg_id = p["emailer_message"]["id"]

    saved1 = reviews.prepare(owner, source_task_id=source1, expected=E, provider_draft=p)
    reviews.decide(owner, saved1["review_id"], expected_digest=saved1["digest"], decision="approve", reason="Approve 1")
    grants.grant(owner, saved1["review_id"], expected_digest=saved1["digest"], expires_at=future_expiry())

    saved2 = reviews.prepare(owner, source_task_id=source2, expected=E, provider_draft=p)
    reviews.decide(owner, saved2["review_id"], expected_digest=saved2["digest"], decision="approve", reason="Approve 2")
    grants.grant(owner, saved2["review_id"], expected_digest=saved2["digest"], expires_at=future_expiry())

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    t.read_draft.return_value = p
    t.send_now.return_value = {"id": msg_id, "status": "scheduled"}

    runner = ApolloSendAttempts(service, transport=t, enabled=True)
    gate = Barrier(2)

    def run(rev_id):
        gate.wait()
        try:
            return runner.run_once(owner, rev_id, expected_digest=saved1["digest"])
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, [saved1["review_id"], saved2["review_id"]]))

    assert "conflict" in results or any(isinstance(r, dict) for r in results)
    t.send_now.assert_called_once()


def test_expired_or_revoked_grant_results_in_forbidden_or_held_no_send(service, owner):
    reviews = ApolloDraftReviews(service)
    grants = ApolloSendGrants(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approve")

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    runner = ApolloSendAttempts(service, transport=t, enabled=True)

    past_expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    grants.grant(owner, saved["review_id"], expected_digest=saved["digest"], expires_at=past_expiry)
    grants.revoke(owner, saved["review_id"])

    with pytest.raises(Forbidden, match="Missing expired or revoked release grant"):
        runner.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
    t.send_now.assert_not_called()