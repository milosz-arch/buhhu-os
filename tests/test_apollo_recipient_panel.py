"""Protected panel -> runtime -> onboarding. PostgreSQL + fake Attio; no credentials or live panel."""
from contextlib import contextmanager
import re
from html import unescape
from unittest.mock import patch

import pytest

from buhhu.db import connect
from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.review_server import ReviewServer
from buhhu.bd.service import BDService
from buhhu.bd.sweep_lab import SweepLabResearch
from buhhu.integrations.attio_records import RecordReceipt
from test_attio_sync_intents import COMPANY_RECORD_ID, OBJECT_IDS, RECORD_ID, WORKSPACE_ID, fake_client
from test_review_server import bootstrap, request, running
from test_sweep_lab import record

EMAIL = 'person@company.invalid'


@pytest.fixture
def source(service, owner):
    return SweepLabResearch(service).record(owner, record())


@contextmanager
def panel(service, **runtime):
    settings = dict(attio_workspace_id=WORKSPACE_ID, attio_workspace_slug='fixture-workspace', attio_object_ids=dict(OBJECT_IDS))
    settings.update(runtime)
    executor = ApolloRuntime(service, expected_email='sender@company.invalid', team_id='5' * 24, **settings)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=executor)
    client = fake_client()
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], COMPANY_RECORD_ID, True)
    with patch.object(ApolloRuntime, '_attio_token', return_value='fictional-token'), \
            patch('buhhu.integrations.attio_records.AttioRecords', return_value=client):
        with running(server):
            yield server, bootstrap(server), client


def post(server, cookie, source, **changes):
    form = dict(csrf=server.csrf_token, source_task_id=source['task_id'], email=EMAIL,
        first_name='Test', last_name='Person', reason='Owner adds recipient')
    return request(server, 'POST', '/apollo-recipient-prepare', data=dict(form, **changes), cookie=cookie, origin=server.origin)


def test_panel_adds_recipient_from_research_paused_and_without_authority(source, service):
    with panel(service) as (server, cookie, client):
        page = request(server, path='/apollo-recipient', cookie=cookie)
        assert page[0] == 200 and source['domain'] in page[2] and not client.mock_calls
        status, headers, _ = post(server, cookie, source)
        assert status == 303 and headers['Location'] == '/apollo-outreach'
        assert post(server, cookie, source)[0] == 303
    client.create_company.assert_called_once_with(domain=source['domain'], name=source['company'])
    client.create_person.assert_called_once_with(email=EMAIL, first_name='Test', last_name='Person',
        full_name='Test Person', company_record_id=COMPANY_RECORD_ID)
    with connect(service.database_url) as conn:
        row = conn.execute('SELECT * FROM apollo_recipient_controls').fetchone()
        assert row['recipient'] == EMAIL and row['state'] == 'paused' and row['checks'] == {}
        for table in ('apollo_draft_reviews', 'apollo_send_grants', 'apollo_send_attempts'):
            assert conn.execute('SELECT count(*) AS n FROM ' + table).fetchone()['n'] == 0


def test_uncertain_write_is_visible_and_only_read_then_same_form_finishes(source, service):
    with panel(service) as (server, cookie, client):
        client.create_person.side_effect = TimeoutError('private-provider-data')
        first = post(server, cookie, source)
        assert first[0] == 200 and 'Nie potwierdzono' in first[2] and 'private-provider-data' not in first[2]
        assert post(server, cookie, source)[0] == 200 and client.create_person.call_count == 1
        key = unescape(re.search(r'name="request_key" value="([^"]+)"', first[2]).group(1))
        client.find_person.return_value = RecordReceipt('people', WORKSPACE_ID, OBJECT_IDS['people'], RECORD_ID, False)
        checked = request(server, 'POST', '/apollo-recipient-reconcile',
            data=dict(csrf=server.csrf_token, request_key=key), cookie=cookie, origin=server.origin)
        assert checked[0] == 200 and 'linked' in checked[2]
        assert post(server, cookie, source)[0] == 303
    assert client.create_person.call_count == 1


@pytest.mark.parametrize('changes,status', [
    (dict(csrf='wrong'), 403), (dict(reason=' '), 400), (dict(source_task_id='not-a-task'), 400),
    (dict(email='not-an-address'), 400),
])
def test_invalid_input_writes_nothing(source, service, changes, status):
    with panel(service) as (server, cookie, client):
        assert post(server, cookie, source, **changes)[0] == status
    client.create_company.assert_not_called()
    client.create_person.assert_not_called()


def test_source_must_be_recorded_research(source, service, owner):
    other = service.create(owner, title='Not research')['id']
    with panel(service) as (server, cookie, client):
        assert post(server, cookie, source, source_task_id=str(other))[0] == 403
    assert not client.mock_calls


def test_onboarding_stays_disabled_without_explicit_object_ids(source, service):
    with panel(service, attio_object_ids=None) as (server, cookie, client):
        assert request(server, path='/apollo-recipient', cookie=cookie)[0] == 503
        assert post(server, cookie, source)[0] == 403
    assert not client.mock_calls
