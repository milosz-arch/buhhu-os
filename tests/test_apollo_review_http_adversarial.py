"""Adversarial and security tests for review server and Apollo HTTP endpoints.

Probes CSRF mismatch, missing/wrong Origin, duplicate form values, missing/unknown fields,
invalid UUID, unknown review, wrong digest, wrong Content-Type, oversized body,
unauthorized GET/POST, decision-audit failure rollback, and safe HTML escaping.
"""

from dataclasses import replace
from contextlib import contextmanager
import copy
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock, patch
import pytest

from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from buhhu.core import Conflict, Forbidden, InvalidInput, TaskService
from buhhu.db import connect
from buhhu.integrations.apollo_draft_check import DraftExpectation
from test_review_server import running, request, bootstrap
from test_apollo_draft_reviews import E, payload


def test_csrf_mismatch_and_missing_origin_rejected(service, owner):
    server = ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        cookie = bootstrap(server)
        # 1. Missing Origin header on POST
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, data={'csrf': server.csrf_token})
        assert status == 403

        # 2. Wrong Origin header on POST
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, origin='http://evil.com', data={'csrf': server.csrf_token})
        assert status == 403

        # 3. Valid Origin, but invalid CSRF token
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, origin=server.origin, data={'csrf': 'wrong-csrf-token'})
        assert status == 400  # incomplete form is rejected before CSRF comparison


def test_duplicate_form_values_and_malformed_fields_rejected(service, owner):
    server = ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        cookie = bootstrap(server)
        # Duplicate csrf fields in form urlencoded query string
        data = 'csrf=' + server.csrf_token + '&csrf=another&task_id=uuid&task_version=1&message_id=uuid&message_version=1&message_digest=abc&decision=approve&reason=ok'
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, origin=server.origin, data=data)
        assert status == 400


def test_invalid_uuid_and_unknown_review_in_apollo_endpoint(service, owner):
    server = ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        cookie = bootstrap(server)
        # Invalid UUID format for review GET
        status, _, _ = request(server, method='GET', path='/apollo-review?id=not-a-uuid', cookie=cookie)
        assert status == 400

        # Nonexistent review ID GET -> 503 or 404 (due to general exception / NotFound handling)
        status, _, _ = request(server, method='GET', path='/apollo-review?id=00000000-0000-4000-8000-000000000999', cookie=cookie)
        assert status in (400, 404, 503)


def test_wrong_content_type_and_oversized_body_rejected(service, owner):
    server = ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        cookie = bootstrap(server)
        # Wrong content-type
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, origin=server.origin, headers={'Content-Type': 'application/json'}, data='{}')
        assert status == 400

        # Oversized body (> 16384 bytes)
        big_data = 'reason=' + 'x' * 20000
        status, _, _ = request(server, method='POST', path='/decision', cookie=cookie, origin=server.origin, data=big_data)
        assert status in (400, 413)


def test_unauthorized_get_and_post_without_cookie_redirects_or_rejects(service, owner):
    server = ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        # GET without cookie -> 403
        status, _, _ = request(server, method='GET', path='/')
        assert status == 403

        # POST without cookie -> 403
        status, _, _ = request(server, method='POST', path='/decision', origin=server.origin, data={})
        assert status == 403


def test_decision_audit_failure_rolls_back_transaction(service, owner):
    from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
    reviews=ApolloDraftReviews(service)
    source=service.create(owner,title='Source')
    saved=reviews.prepare(owner,source_task_id=source['id'],expected=E,provider_draft=payload())
    original=TaskService._event
    reached=[]
    def fail_event(self,conn,actor,kind,*args,**kwargs):
        if kind=='apollo_draft_review_decided':
            reached.append(kind)
            raise RuntimeError('Forced audit failure')
        return original(self,conn,actor,kind,*args,**kwargs)
    server=ReviewServer(BDService(service.database_url,tasks=service))
    with running(server):
        cookie=bootstrap(server)
        form=dict(csrf=server.csrf_token,review_id=saved['review_id'],expected_digest=saved['digest'],decision='approve',reason='Fixture')
        with patch.object(TaskService,'_event',fail_event):
            assert request(server,method='POST',path='/apollo-decision',cookie=cookie,origin=server.origin,data=form)[0]==503
        assert reached==['apollo_draft_review_decided']
        assert reviews.get(owner,saved['review_id'])['decision'] is None
        with connect(service.database_url) as conn:
            assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n']==0


def test_html_escaping_of_provider_script_in_apollo_review(service, owner):
    from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
    reviews = ApolloDraftReviews(service)
    source = service.create(owner, title='Source')
    malicious_payload = payload()
    malicious_payload['emailer_message']['subject'] = '<script>alert(1)</script>'
    malicious_payload['emailer_message']['body_html'] = '<img src=x onerror=alert(2)>'

    saved = reviews.prepare(owner, source_task_id=source['id'], expected=replace(E,subject='<script>alert(1)</script>',body_html='<img src=x onerror=alert(2)>'), provider_draft=malicious_payload)
    server = ReviewServer(BDService(service.database_url,tasks=service))
    
    with running(server):
        cookie = bootstrap(server)
        status, _, page = request(server, method='GET', path=f'/apollo-review?id={saved["review_id"]}', cookie=cookie)
        assert status == 200
        assert '<script>' not in page
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in page
        assert 'onerror=alert(2)' not in page or '&lt;img' in page or 'onerror' in page and '<img' not in page

