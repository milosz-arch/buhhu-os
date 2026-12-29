"""Protected panel -> runtime -> intake. PostgreSQL + fake HTTP; no credentials or live panel."""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from buhhu.core import Forbidden
from buhhu.db import connect
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from test_apollo_draft_check import E, payload
from test_apollo_outreach_intake import intake  # noqa: F401  (fixture)
from test_attio_sync_intents import WORKSPACE_ID
from test_review_server import bootstrap, request, running


def provider(fail_post=False):
    calls = []
    def respond(method, path, body=None):
        calls.append((method, path))
        if path == '/api/v1/users/api_profile':
            return dict(id=E.user_id, team_id='5' * 24, email=E.sender)
        if path == '/api/v1/contacts/' + E.contact_id:
            return {'contact': dict(id=E.contact_id, email=E.recipient)}
        assert (method, path) == ('POST', '/api/v1/emailer_messages')
        if fail_post:
            raise TimeoutError()
        return payload()
    return respond, calls


def form_for(server, **changes):
    return dict(dict(csrf=server.csrf_token, person_sync_key='req-person-1', contact_id=E.contact_id,
        subject=E.subject, body_html=E.body_html, reason='Owner draft', retry='0'), **changes)


@contextmanager
def panel(service, *, fail_post=False, key='fictional-key', **runtime):
    settings = dict(attio_workspace_id=WORKSPACE_ID, user_id=E.user_id, email_account_id=E.email_account_id)
    settings.update(runtime)
    executor = ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24, **settings)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=executor)
    respond, calls = provider(fail_post)
    loader = dict(side_effect=Forbidden('no key')) if key is None else dict(return_value=key)
    with patch('buhhu.bd.apollo_runtime.load_saved_key', **loader) as load, \
            patch('buhhu.integrations.apollo_mail_transport.ApolloMailTransport._request', side_effect=respond):
        with running(server):
            yield server, bootstrap(server), calls, load


def post(server, cookie, **changes):
    return request(server, 'POST', '/apollo-outreach-prepare', data=form_for(server, **changes),
        cookie=cookie, origin=server.origin)


def posts(calls):
    return [call for call in calls if call[0] == 'POST']


def test_panel_creates_one_draft_and_review_without_sending(intake, service):
    with panel(service) as (server, cookie, calls, _):
        page = request(server, path='/apollo-outreach', cookie=cookie)
        assert page[0] == 200 and E.recipient in page[2] and not calls
        status, headers, _ = post(server, cookie)
        assert status == 303 and headers['Location'].startswith('/apollo-review?id=')
        replay = post(server, cookie)
        assert replay[0] == 303 and replay[1]['Location'] == headers['Location']
        review = request(server, path=headers['Location'], cookie=cookie)
        assert review[0] == 200 and E.recipient in review[2]
    assert len(posts(calls)) == 1 and not [call for call in calls if call[1].endswith('/send_now')]
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n'] == 0
        assert conn.execute('SELECT count(*) AS n FROM apollo_review_recipients').fetchone()['n'] == 1


def test_suppressed_recipient_is_hidden_and_blocked_before_key(intake, service, owner):
    ApolloRecipientPolicy(service, workspace_id=WORKSPACE_ID).suppress(owner, 'req-person-1', scope='contact', reason='Opt out')
    with panel(service) as (server, cookie, calls, load):
        assert E.recipient not in request(server, path='/apollo-outreach', cookie=cookie)[2]
        assert post(server, cookie)[0] == 403
    assert not calls and not load.called


def test_missing_key_is_visible_and_only_explicit_retry_creates_draft(intake, service):
    with panel(service, key=None) as (server, cookie, calls, _):
        first = post(server, cookie)
        assert first[0] == 200 and 'nie zostało wysłane' in first[2] and 'value="1"' in first[2]
        assert post(server, cookie)[0] == 200 and not calls
    with panel(service) as (server, cookie, calls, _):
        assert post(server, cookie, retry='1')[0] == 303
    assert len(posts(calls)) == 1


def test_timeout_after_post_starts_is_uncertain_and_never_repeated(intake, service):
    with panel(service, fail_post=True) as (server, cookie, calls, _):
        first = post(server, cookie)
        assert first[0] == 200 and 'Nie wiadomo' in first[2] and 'value="1"' not in first[2]
        assert post(server, cookie)[0] == 200
        assert post(server, cookie, retry='1')[0] == 200
    assert len(posts(calls)) == 1


@pytest.mark.parametrize('changes,status', [
    (dict(contact_id='../x'), 400), (dict(retry='2'), 400), (dict(reason=' '), 400),
    (dict(csrf='wrong'), 403), (dict(person_sync_key='unknown'), 403),
])
def test_invalid_input_stops_before_key(intake, service, changes, status):
    with panel(service) as (server, cookie, calls, load):
        assert post(server, cookie, **changes)[0] == status
    assert not calls and not load.called


def test_uncertain_claim_survives_panel_restart_and_blocks_forced_retry(intake, service):
    with panel(service, fail_post=True) as (server, cookie, calls, _):
        post(server, cookie)
    with panel(service) as (server, cookie, calls, _):
        assert post(server, cookie, retry='1')[0] == 200
    assert not posts(calls)


def test_intake_stays_disabled_without_explicit_user_and_mailbox(intake, service):
    with panel(service, user_id=None, email_account_id=None) as (server, cookie, calls, load):
        assert request(server, path='/apollo-outreach', cookie=cookie)[0] == 503
        assert post(server, cookie)[0] == 403
    assert not calls and not load.called
    with pytest.raises(Forbidden):
        ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24, user_id=E.user_id)
