from dataclasses import replace
"""Comprehensive HTTP adversarial and followup tests for Apollo draft review server endpoints."""

from http.client import HTTPConnection
from unittest.mock import patch
import pytest

from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from buhhu.core import TaskService
from test_review_server import running, request, bootstrap
from test_apollo_draft_reviews import E, payload


def test_apollo_form_wrong_csrf_returns_403(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with running(server):
        cookie = bootstrap(server)
        form = {
            "csrf": "wrong-csrf-token",
            "review_id": saved["review_id"],
            "expected_digest": saved["digest"],
            "decision": "approve",
            "reason": "Test approval",
        }
        status, _, _ = request(server, method="POST", path="/apollo-decision", data=form, cookie=cookie, origin=server.origin)
        assert status == 403


def test_apollo_form_missing_or_unknown_fields_returns_400(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with running(server):
        cookie = bootstrap(server)
        # Missing expected_digest
        form_missing = {
            "csrf": server.csrf_token,
            "review_id": saved["review_id"],
            "decision": "approve",
            "reason": "Missing field",
        }
        status, _, _ = request(server, method="POST", path="/apollo-decision", data=form_missing, cookie=cookie, origin=server.origin)
        assert status == 400

        # Unknown extra field
        form_unknown = {
            "csrf": server.csrf_token,
            "review_id": saved["review_id"],
            "expected_digest": saved["digest"],
            "decision": "approve",
            "reason": "Extra field",
            "unexpected": "field",
        }
        status, _, _ = request(server, method="POST", path="/apollo-decision", data=form_unknown, cookie=cookie, origin=server.origin)
        assert status == 400


def test_duplicated_origin_header_via_http_connection(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with running(server):
        cookie = bootstrap(server)
        conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
        try:
            headers = {
                "Cookie": cookie,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": server.origin,
            }
            body=("csrf=" + server.csrf_token).encode()
            conn.putrequest("POST", "/apollo-decision")
            for key,value in headers.items():conn.putheader(key,value)
            conn.putheader("Origin",server.origin)
            conn.putheader("Content-Length",str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            assert response.status == 403
        finally:
            conn.close()


def test_queue_escaping_for_malicious_subject_in_apollo_review(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    malicious = payload()
    malicious["emailer_message"]["subject"] = '<script>alert("xss")</script>'
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=replace(E,subject=malicious["emailer_message"]["subject"]), provider_draft=malicious)

    with running(server):
        cookie = bootstrap(server)
        status, _, page = request(server, method="GET", path="/apollo-reviews", cookie=cookie)
        assert status == 200
        assert "<script>" not in page
        assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in page or "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in page


def test_decision_unchanged_on_rejection(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    with running(server):
        cookie = bootstrap(server)
        form = {
            "csrf": server.csrf_token,
            "review_id": saved["review_id"],
            "expected_digest": saved["digest"],
            "decision": "reject",
            "reason": "Rejected version",
        }
        status, _, _ = request(server, method="POST", path="/apollo-decision", data=form, cookie=cookie, origin=server.origin)
        assert status == 303

        review_obj = server.apollo_reviews.get(owner, saved["review_id"])
        assert review_obj["decision"] == "reject"
        assert review_obj["send_authorized"] is False


def test_decision_audit_failure_rollback(service, owner):
    bd = BDService(service.database_url, tasks=service)
    server = ReviewServer(bd)
    source = service.create(owner, title="Source")["id"]
    saved = server.apollo_reviews.prepare(owner, source_task_id=source, expected=E, provider_draft=payload())

    original_event = TaskService._event
    def fail_event(self, conn, actor, kind, *args, **kwargs):
        if kind == "apollo_draft_review_decided":
            raise RuntimeError("Forced decision audit failure")
        return original_event(self, conn, actor, kind, *args, **kwargs)

    with patch.object(TaskService, "_event", fail_event):
        with running(server):
            cookie = bootstrap(server)
            form = {
                "csrf": server.csrf_token,
                "review_id": saved["review_id"],
                "expected_digest": saved["digest"],
                "decision": "approve",
                "reason": "Test audit rollback",
            }
            status, _, _ = request(server, method="POST", path="/apollo-decision", data=form, cookie=cookie, origin=server.origin)
            assert status in (503, 400, 409)

        review_obj = server.apollo_reviews.get(owner, saved["review_id"])
        assert review_obj["decision"] is None

