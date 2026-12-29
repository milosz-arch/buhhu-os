"""One-shot runtime wiring: mocked provider, real atomic PostgreSQL staging."""
from unittest.mock import Mock,patch
import pytest
from buhhu.bd.inbound_store import InboundStore
from buhhu.core import Actor,Forbidden
from buhhu.db import connect
from buhhu.integrations.gmail_intake import stage_gmail_once,main
from buhhu.integrations.gmail_reader import GmailReadError
from buhhu.integrations.gmail_read_collector import PipelineReadError
from test_gmail_ingestion import wire_batch,http_response


def stage(service,owner,loader,**kwargs):
    options={'expected_email':'owner@company.invalid','query':'from:buyer@company.invalid'}
    options.update(kwargs)
    return stage_gmail_once(InboundStore(service),owner,credential_loader=loader,**options)


@pytest.mark.parametrize('kwargs',[{'query':None},{'query':''},{'query':'in:inbox\n'},{'max_messages':True},{'max_pages':0},{'page_token':'\n'}])
def test_invalid_scope_or_bounds_before_credential_or_network(service,owner,kwargs):
    loader=Mock()
    with pytest.raises((GmailReadError,PipelineReadError)):
        stage(service,owner,loader,**kwargs)
    loader.assert_not_called()


def test_unauthorized_actor_cannot_touch_credentials(service):
    loader=Mock()
    with pytest.raises(Forbidden): stage(service,Actor('foreign','human'),loader)
    loader.assert_not_called()


def test_runtime_stages_once_and_replay_is_idempotent(service,owner):
    loader=Mock(return_value=Mock(token='fictional-token'))
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        factory.return_value.getresponse.side_effect=wire_batch()+wire_batch()
        first=stage(service,owner,loader).summary();second=stage(service,owner,loader).summary()
    assert first['inserted']==first['core_tasks_created']==1
    assert second['inserted']==second['core_tasks_created']==0
    assert second['duplicates']==1
    assert first['business_processed'] is first['durable_checkpoint_advanced'] is False
    assert 'fictional-token' not in str(first) and 'buyer@' not in str(first)
    assert set(loader.call_args.kwargs)=={'expected_email'}
    with connect(service.database_url) as c:
        assert c.execute('SELECT count(*) AS n FROM inbound_messages').fetchone()['n']==1
        assert c.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n']==0


def test_partial_listing_is_not_reported_as_processed(service,owner):
    loader=Mock(return_value=Mock(token='fictional-token'))
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        factory.return_value.getresponse.side_effect=[http_response({'emailAddress':'owner@company.invalid'}),http_response({'messages':[],'nextPageToken':'private-continuation'})]
        result=stage(service,owner,loader)
    assert result.receipt.next_page_token=='private-continuation'
    summary=result.summary()
    assert summary['has_continuation'] is True and summary['listing_complete'] is False
    assert 'private-continuation' not in str(summary)


def test_cli_default_only_verifies_profile(capsys):
    with patch('buhhu.integrations.gmail_intake.load_gmail_credentials') as credentials,patch('buhhu.integrations.gmail_intake.stage_gmail_once') as intake:
        assert main(['--email','owner@company.invalid'])==0
        credentials.assert_called_once_with(expected_email='owner@company.invalid')
        intake.assert_not_called()
    assert 'saved_identity_verified' in capsys.readouterr().out


def test_cli_does_not_leak_provider_or_database_failure(capsys):
    with patch('buhhu.integrations.gmail_intake.load_gmail_credentials',side_effect=RuntimeError('token password private-email')):
        assert main(['--email','owner@company.invalid'])==2
    output=capsys.readouterr().out
    assert 'intake_not_confirmed' in output and 'check_storage_before_retry' in output
    assert not any(value in output for value in ('password','private-email','token'))
