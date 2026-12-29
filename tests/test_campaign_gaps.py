"""Integration and adversarial reproduction tests for campaign-readiness gaps in Apollo send execution.

Characterizes the injected low-level executor and permanently synthetic BD isolation.
This does NOT describe the default live ApolloRuntime: it now requires recipient policy.
Provider I/O is fake; the synthetic contact is intentionally unrelated to E.recipient.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import pytest

from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_send_grants import ApolloSendGrants
from buhhu.bd.apollo_send_attempts import ApolloSendAttempts
from buhhu.bd.service import BDService, CHECKS
from buhhu.core import Conflict, Forbidden, TaskService
from buhhu.db import connect
from test_apollo_draft_reviews import E, payload


def test_ordinary_core_source_review_grant_run_once_succeeds_without_bd_checks(service, owner):
    """Documents the current gap: ordinary Core source task -> review -> grant -> run_once succeeds
    even though BDService suppression, eligibility checks, and sequence lifecycle rules are NOT invoked.
    """
    reviews = ApolloDraftReviews(service)
    grants = ApolloSendGrants(service)
    source = service.create(owner, title="Ordinary Core source task")["id"]
    p = payload()
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=p)
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approve ordinary task")
    
    future_time = datetime.now(timezone.utc) + timedelta(hours=1)
    grants.grant(owner, saved["review_id"], expected_digest=saved["digest"], expires_at=future_time)

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    t.read_draft.return_value = p
    t.send_now.return_value = {"id": p["emailer_message"]["id"], "status": "scheduled"}

    runner = ApolloSendAttempts(service, transport=t, enabled=True)
    res = runner.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
    
    assert res["status"] == "accepted"
    t.send_now.assert_called_once()

    with connect(service.database_url) as conn:
        outbox_count = conn.execute("SELECT count(*) AS n FROM bd_outbox").fetchone()["n"]
        message_versions_count = conn.execute("SELECT count(*) AS n FROM bd_message_versions").fetchone()["n"]
        assert outbox_count == 0
        assert message_versions_count == 0


def test_synthetic_bd_fixtures_suppression_does_not_affect_decoupled_apollo_review(service, owner):
    """Demonstrates that synthetic BDService suppression state is isolated and
    does not automatically propagate to or block decoupled ApolloDraftReviews / ApolloSendAttempts.
    """
    bd = BDService(service.database_url, tasks=service)
    bd.seed(owner)
    
    discovery = bd.research(owner, "gap-test", event_id="research:gap-test")
    company = bd.company(discovery["company_id"])
    contact = bd.add_contact(owner, company["id"], name="Suppressed Buyer", email=f"buyer@{company['domain']}", role="CTO", source="mock://contact")
    bd.stop(owner, company["id"], reason="Company opted out", suppress=True)

    assert bd.company(company["id"])["suppressed"] is True

    reviews = ApolloDraftReviews(service)
    grants = ApolloSendGrants(service)
    source = service.create(owner, title="Ordinary task alongside suppressed BD record")["id"]
    p = payload()
    
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=p)
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approve despite BD suppression")
    grants.grant(owner, saved["review_id"], expected_digest=saved["digest"], expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    t = Mock(allow_send=True, expected_email=E.sender, user_id=E.user_id, email_account_id=E.email_account_id)
    t.read_draft.return_value = p
    t.send_now.return_value = {"id": p["emailer_message"]["id"], "status": "scheduled"}

    runner = ApolloSendAttempts(service, transport=t, enabled=True)
    res = runner.run_once(owner, saved["review_id"], expected_digest=saved["digest"])
    
    assert res["status"] == "accepted"
    t.send_now.assert_called_once()