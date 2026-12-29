"""Protected read-only case list. PostgreSQL only; no credentials, providers or live panel."""
from unittest.mock import patch

from buhhu.bd.apollo_runtime import ApolloRuntime
from buhhu.bd.review_server import ReviewServer, render_open_cases
from buhhu.bd.service import BDService
from test_attio_sync_intents import WORKSPACE_ID, fake_client, prepare_company
from test_review_server import bootstrap, request, running


def server_for(service, **runtime):
    executor = ApolloRuntime(service, expected_email='sender@company.invalid', team_id='5' * 24, **runtime)
    return ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=executor)


def test_panel_shows_real_open_case_without_credentials(service, owner):
    source = service.create(owner, title='Source')['id']
    prepare_company(service, owner, client=fake_client(), source_task_id=source)
    server = server_for(service, attio_workspace_id=WORKSPACE_ID)
    with patch('buhhu.bd.apollo_runtime.load_saved_key') as key, patch.object(ApolloRuntime, '_attio_token') as token:
        with running(server):
            cookie = bootstrap(server)
            assert request(server, path='/apollo-cases')[0] == 403
            status, _, page = request(server, path='/apollo-cases', cookie=cookie)
            assert status == 200 and 'Synchronizacja CRM' in page and 'Brak spraw' not in page
    assert not key.called and not token.called


def test_empty_list_and_missing_reply_integration_are_stated(service):
    server = server_for(service)
    with running(server):
        page = request(server, path='/apollo-cases', cookie=bootstrap(server))[2]
    assert 'Brak spraw do uwagi' in page and 'Odpowiedzi nie zostały sprawdzone' in page


def test_case_text_and_link_are_escaped():
    page = render_open_cases(dict(items=[dict(kind='<x>', id='1', timestamp='<t>', summary='<s>', action_path='/a"b')],
        limit=100, has_more=True, scan_truncated=True, replies_checked=True))
    assert '<s>' not in page and '<x>' not in page and 'href="/a&quot;b"' in page
    assert 'Pokazano pierwsze 100' in page and 'tylko 100 najnowszych' in page
