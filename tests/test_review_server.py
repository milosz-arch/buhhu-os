"""Loopback capability/session/CSRF boundary and real Core decision persistence."""

from contextlib import contextmanager
import copy
from http.client import HTTPConnection
from html.parser import HTMLParser
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import pytest

from buhhu.bd.review_server import ReviewServer, render_review_document
from buhhu.bd.service import BDService
from buhhu.core import Conflict
from buhhu.db import connect
from test_action_center_view import _make_valid_snapshot
from test_bd import account


@contextmanager
def running(server):
    thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(server, method='GET', path='/', *, data=None, cookie=None, origin=None, headers=None):
    supplied = dict(headers or {})
    if cookie:
        supplied['Cookie'] = cookie
    if origin:
        supplied['Origin'] = origin
    if data is not None:
        supplied.setdefault('Content-Type', 'application/x-www-form-urlencoded')
        data = urlencode(data) if isinstance(data, dict) else data
    connection = HTTPConnection('127.0.0.1', server.server_address[1], timeout=10)
    try:
        connection.request(method, path, body=data, headers=supplied)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode('utf-8')
    finally:
        connection.close()


def bootstrap(server):
    status, headers, _ = request(server, path=urlsplit(server.access_url).path + '?' + urlsplit(server.access_url).query)
    assert status == 303
    assert headers['Location'] == '/'
    assert 'HttpOnly' in headers['Set-Cookie'] and 'SameSite=Strict' in headers['Set-Cookie']
    return headers['Set-Cookie'].split(';', 1)[0]


class Forms(HTMLParser):
    def __init__(self):
        super().__init__()
        self.forms = []
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self.forms.append({})
        if tag == 'input' and attrs.get('type') == 'hidden':
            self.forms[-1][attrs['name']] = attrs['value']


@pytest.fixture
def fake_server():
    snapshot = _make_valid_snapshot()
    calls = []
    class Projection:
        def review_context(self, actor):
            return copy.deepcopy(snapshot), {snapshot['items'][0]['task_id']}
    def submit(bd, actor, **form):
        calls.append((actor, form))
        snapshot['items'][0]['state'] = 'waiting'
    server = ReviewServer(SimpleNamespace(owner_id='buhhu'), projection=Projection(), submit=submit)
    with running(server):
        yield server, calls


def form_for(server, cookie):
    status, _, page = request(server, cookie=cookie)
    assert status == 200
    parser = Forms()
    parser.feed(page)
    return next(f for f in parser.forms if 'csrf' in f) | {'decision': 'approve', 'reason': ''}


def test_private_bootstrap_required_and_cannot_be_reused_without_session(fake_server):
    server, calls = fake_server
    assert request(server)[0] == 403
    assert request(server, path='/?access=wrong')[0] == 403
    cookie = bootstrap(server)
    status, headers, page = request(server, cookie=cookie)
    assert status == 200 and 'Zatwierdź wersję' in page
    assert headers['Cache-Control'] == 'no-store'
    assert headers['Referrer-Policy'] == 'same-origin'
    assert "frame-ancestors 'none'" in headers['Content-Security-Policy']
    assert request(server, path='/?' + urlencode({'access': server.bootstrap_token}))[0] == 403
    assert calls == []


def test_host_and_query_rejection_does_not_consume_bootstrap(fake_server):
    server, calls = fake_server
    assert request(server, path='/?access=wrong', headers={'Host': 'foreign.invalid'})[0] == 403
    assert request(server, path='/?access=a&access=b')[0] == 400
    assert request(server, path='/?access=%FF')[0] == 400
    bootstrap(server)
    assert calls == []


@pytest.mark.parametrize('origin', [None, 'https://foreign.invalid', 'null'])
def test_cross_origin_or_missing_origin_cannot_submit(fake_server, origin):
    server, calls = fake_server
    cookie = bootstrap(server)
    form = form_for(server, cookie)
    assert request(server, 'POST', '/decision', data=form, cookie=cookie, origin=origin)[0] == 403
    assert calls == []


def test_valid_submission_uses_fixed_owner_and_exact_display_context(fake_server):
    server, calls = fake_server
    cookie = bootstrap(server)
    form = form_for(server, cookie)
    assert request(server, 'POST', '/decision', data=form, cookie=cookie, origin=server.origin)[0] == 303
    actor, supplied = calls[0]
    assert actor.id == 'buhhu' and actor.kind == 'human'
    assert supplied['message_digest'] == form['message_digest']
    assert supplied['task_version'] == int(form['task_version'])
    assert supplied['reason']
    status, _, page = request(server, cookie=cookie)
    assert status == 200 and 'Zapisano decyzję' in page and 'action="/decision"' not in page


@pytest.mark.parametrize('bad', ['csrf', 'actor', 'duplicate', 'content_type', 'too_large', 'bad_version', 'encoding'])
def test_malformed_or_untrusted_forms_never_reach_decision(fake_server, bad):
    server, calls = fake_server
    cookie = bootstrap(server)
    form = form_for(server, cookie)
    headers = {}
    expected = 400
    if bad == 'csrf':
        form['csrf'] = 'wrong'
        expected = 403
    elif bad == 'actor':
        form['actor'] = 'human:buhhu'
    elif bad == 'duplicate':
        form = urlencode(form) + '&decision=reject'
    elif bad == 'content_type':
        headers['Content-Type'] = 'application/json'
    elif bad == 'too_large':
        form = 'x' * 16385
        expected = 413
    elif bad == 'encoding':
        form = urlencode(form).replace('reason=', 'reason=%FF')
    else:
        form['task_version'] = 'True'
    assert request(server, 'POST', '/decision', data=form, cookie=cookie, origin=server.origin, headers=headers)[0] == expected
    assert calls == []


def test_stale_decision_returns_conflict_without_private_error_text(fake_server):
    server, _ = fake_server
    def stale(*args, **kwargs):
        raise Conflict('PRIVATE_DB_DETAILS')
    server.submit = stale
    cookie = bootstrap(server)
    status, _, page = request(server, 'POST', '/decision', data=form_for(server, cookie), cookie=cookie, origin=server.origin)
    assert status == 409 and 'PRIVATE_DB_DETAILS' not in page


def test_read_only_renderer_contract_and_nonreviewable_cards_have_no_forms():
    snapshot = _make_valid_snapshot()
    assert '<form' not in render_review_document(snapshot, set(), 'csrf')
    assert '<form' in render_review_document(snapshot, {snapshot['items'][0]['task_id']}, 'csrf')
    snapshot['items'][0].update(state='blocked', block_reason='Unknown outcome')
    assert '<form' not in render_review_document(snapshot, {snapshot['items'][0]['task_id']}, 'csrf')


def test_browser_post_persists_one_core_grant_and_never_enqueues_send(service, owner):
    bd = BDService(service.database_url, tasks=service)
    bd.seed(owner)
    _, contact = account(bd, owner)
    draft = bd.draft(owner, contact['id'])
    with running(ReviewServer(bd)) as server:
        cookie = bootstrap(server)
        form = form_for(server, cookie)
        assert form['message_id'] == draft['message_id'] and form['message_digest'] == draft['digest']
        assert request(server, 'POST', '/decision', data=form, cookie=cookie, origin=server.origin)[0] == 303
        assert bd.message(draft['message_id'])['status'] == 'approved'
        assert request(server, 'POST', '/decision', data=form, cookie=cookie, origin=server.origin)[0] == 409
        assert 'action="/decision"' not in request(server, cookie=cookie)[2]
    with connect(bd.database_url) as conn:
        grants = conn.execute('SELECT * FROM bd_approvals').fetchall()
        assert len(grants) == 1 and grants[0]['action'] == 'email.simulate_send'
        assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n'] == 0
