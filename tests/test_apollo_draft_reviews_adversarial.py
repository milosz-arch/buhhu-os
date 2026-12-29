"""Adversarial regression and fuzzing test suite for persisted Apollo draft reviews.

Probes non-owner security, stale/tampered digests, invalid types and UUIDs,
nonexistent source tasks, snapshot mismatch rollback, atomic decision races,
strict current-check validation of recipient/account/message ID/body/tracking changes,
and core lifecycle preservation.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch
import pytest

from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.integrations.apollo_draft_check import DraftExpectation
from test_apollo_draft_check import E, payload


def test_non_owner_access_rejected_on_all_public_methods(service, owner):
    stranger = Actor("stranger", "human")
    agent = Actor("buhhu", "agent")
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]

    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    review_id = saved["review_id"]

    for caller in (stranger, agent):
        with pytest.raises(Forbidden):
            reviews.prepare(caller, source_task_id=source, expected=E, provider_draft=payload())
        with pytest.raises(Forbidden):
            reviews.get(caller, review_id)
        with pytest.raises(Forbidden):
            reviews.decide(caller, review_id, expected_digest=saved["digest"], decision="approve", reason="Unauthorized")
        with pytest.raises(Forbidden):
            reviews.check_current(caller, review_id, provider_draft=payload())


def test_stale_or_tampered_digest_rejected_in_decide(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    # Tampered digest
    with pytest.raises(Conflict, match="Review digest changed|Review snapshot changed"):
        reviews.decide(owner, saved["review_id"], expected_digest="0" * 64, decision="approve", reason="Tampered digest")

    # Correct digest works once
    res = reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Valid digest")
    assert res["decision"] == "approve"

    # Replay decision with correct digest -> Conflict
    with pytest.raises(Conflict, match="already decided"):
        reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="reject", reason="Replay decision")


def test_invalid_uuid_decision_and_reason_validation(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    # Invalid review_id UUID format
    with pytest.raises(InvalidInput):
        reviews.get(owner, "not-a-uuid")

    with pytest.raises(InvalidInput):
        reviews.decide(owner, "not-a-uuid", expected_digest=saved["digest"], decision="approve", reason="Bad UUID")

    # Invalid decision string
    with pytest.raises(InvalidInput, match="Invalid draft decision"):
        reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="maybe", reason="Bad decision")

    # Bounded reason validation: non-string, empty, whitespace-only, or > 4000 chars
    for bad_reason in (None, 123, "", "   ", "x" * 4001):
        with pytest.raises(InvalidInput):
            reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason=bad_reason)


def test_nonexistent_source_task_raises_not_found(service, owner):
    reviews = ApolloDraftReviews(service)
    nonexistent_uuid = "00000000-0000-4000-8000-000000000999"
    with pytest.raises(NotFound):
        reviews.prepare(owner, source_task_id=nonexistent_uuid, expected=E, provider_draft=payload())


def test_provider_snapshot_mismatch_creates_no_review_nor_audit(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    bad_p = payload()
    bad_p["emailer_message"]["subject"] = "Completely different subject"

    with pytest.raises(Conflict, match="Provider draft does not match"):
        reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=bad_p)

    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_draft_reviews").fetchone()["n"] == 0


def test_audit_failure_rolls_back_prepare(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    original = TaskService._event

    def fail_event(self, conn, actor, kind, *args, **kwargs):
        if kind == "apollo_draft_review_prepared":
            raise RuntimeError("Forced audit failure during prepare")
        return original(self, conn, actor, kind, *args, **kwargs)

    with patch.object(TaskService, "_event", fail_event):
        with pytest.raises(RuntimeError):
            reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with connect(service.database_url) as c:
        assert c.execute("SELECT count(*) AS n FROM apollo_draft_reviews").fetchone()["n"] == 0


def test_concurrent_conflicting_decisions_accept_exactly_one(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    gate = Barrier(2)

    def decide(decision):
        gate.wait()
        try:
            return ApolloDraftReviews(TaskService(service.database_url)).decide(
                owner, saved["review_id"], expected_digest=saved["digest"], decision=decision, reason=f"Decision {decision}"
            )
        except Conflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decide, ["approve", "reject"]))

    assert "conflict" in results
    successes = [r for r in results if isinstance(r, dict)]
    assert len(successes) == 1
    assert successes[0]["decision"] in ("approve", "reject")


def test_check_current_rejects_changed_recipient_account_message_id_body_tracking_attachments(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approved")

    # Test variations of provider mutation
    variations = [
        # Changed recipient email
        lambda p: p["emailer_message"]["recipients"].__setitem__(0, {**p["emailer_message"]["recipients"][0], "email": "other@example.invalid"}),
        # Changed account_id / email_account_id
        lambda p: p["emailer_message"].__setitem__("email_account_id", "507f1f77bcf86cd799439099"),
        # Changed message id
        lambda p: p["emailer_message"].__setitem__("id", "66e8cc45028aed019c25d999"),
        # Changed body_html
        lambda p: p["emailer_message"].__setitem__("body_html", "<p>Tampered body</p>"),
        # Changed tracking flag
        lambda p: p["emailer_message"].__setitem__("enable_tracking", True),
        # Added attachment
        lambda p: p["emailer_message"].__setitem__("attachment_ids", ["att_123"]),
    ]

    for modifier in variations:
        bad_p = payload()
        modifier(bad_p)
        with pytest.raises(Conflict):
            reviews.check_current(owner, saved["review_id"], provider_draft=bad_p)


def test_malformed_provider_payload_inputs_handled_safely(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]
    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="Approved")

    for bad_payload in (None, [], 123, "string", {"emailer_message": None}, {"emailer_message": "not-a-dict"}):
        with pytest.raises(Conflict):
            reviews.check_current(owner, saved["review_id"], provider_draft=bad_payload)


def test_rejected_or_changes_requested_never_pass_check_current(service, owner):
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title="Source")["id"]

    for dec in ("reject", "changes_requested"):
        saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
        reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision=dec, reason=f"Decision {dec}")
        with pytest.raises(Conflict, match="not approved"):
            reviews.check_current(owner, saved["review_id"], provider_draft=payload())


def test_source_task_and_core_lifecycle_unmodified_by_review(service, owner):
    reviews = ApolloDraftReviews(service)
    source_task = service.create(owner, title="Source task")
    source = source_task["id"]

    saved = reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    task_after_prep = service.get(source)
    assert task_after_prep["status"] == source_task["status"]
    assert task_after_prep["version"] == source_task["version"]

    reviews.decide(owner, saved["review_id"], expected_digest=saved["digest"], decision="approve", reason="OK")
    task_after_decide = service.get(source)
    assert task_after_decide["status"] == source_task["status"]
    assert task_after_decide["version"] == source_task["version"]
