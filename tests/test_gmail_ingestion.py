"""Mock HTTPS responses, real PostgreSQL/Core; no actual Gmail connection."""
import base64
import json
from unittest.mock import Mock, patch

import pytest

from buhhu.bd.inbound_store import InboundStore
from buhhu.db import connect
from buhhu.integrations.gmail_reader import GmailReader, GmailReadError, read_into_store
from buhhu.integrations.gmail_read_collector import PipelineReadError


def http_response(value):
    response = Mock(status=200)
    response.read.return_value = json.dumps(value).encode()
    return response


def client():
    return GmailReader('fictional-oauth-token', expected_email='owner@company.invalid',
                       query='from:buyer@company.invalid')


def wire_batch():
    raw = b'From: buyer@company.invalid\r\nSubject: fixture\r\n\r\nHello'
    return [http_response({'emailAddress': 'owner@company.invalid'}),
            http_response({'messages': [{'id': 'fictional-gmail-id'}]}),
            http_response({'id': 'fictional-gmail-id', 'raw': base64.urlsafe_b64encode(raw).decode()})]


def test_http_collection_to_postgres_replay_is_one_core_task(service, owner):
    store = InboundStore(service)
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        connection = factory.return_value
        connection.getresponse.side_effect = wire_batch() + wire_batch()
        first = read_into_store(client(), store, owner)
        second = read_into_store(client(), store, owner)
        assert len(first.ingestion.inserted_keys) == len(first.ingestion.created_task_ids) == 1
        assert not second.ingestion.inserted_keys and not second.ingestion.created_task_ids
        assert second.ingestion.duplicate_keys == first.ingestion.inserted_keys
        assert first.listing_complete and first.next_page_token is None
        assert connection.request.call_count == 6
        assert all(call.args[0] == 'GET' for call in connection.request.call_args_list)
    with connect(service.database_url) as conn:
        rows = conn.execute('SELECT * FROM inbound_messages').fetchall()
        assert len(rows) == 1 and rows[0]['mailbox_id'] == 'owner@company.invalid'
        task_id = first.ingestion.created_task_ids[0]
        assert conn.execute('SELECT count(*) AS n FROM tasks WHERE id=%s', (task_id,)).fetchone()['n'] == 1
        assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n'] == 0


def test_wrong_account_never_lists_or_persists_messages(service, owner):
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        connection = factory.return_value
        connection.getresponse.return_value = http_response({'emailAddress': 'other@company.invalid'})
        with pytest.raises(GmailReadError, match='mailbox_identity_mismatch'):
            read_into_store(client(), InboundStore(service), owner)
        assert connection.request.call_count == 1
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM inbound_messages').fetchone()['n'] == 0


def test_database_failure_returns_no_continuation_and_replay_can_commit(service, owner, monkeypatch):
    store = InboundStore(service)
    original = store.ingest_gmail_batch
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        connection = factory.return_value
        connection.getresponse.side_effect = wire_batch() + wire_batch()
        with monkeypatch.context() as patcher:
            def fail(*args, **kwargs):
                raise RuntimeError('simulated database outage')
            patcher.setattr(store, 'ingest_gmail_batch', fail)
            with pytest.raises(RuntimeError):
                read_into_store(client(), store, owner)
        assert store.ingest_gmail_batch == original
        assert len(read_into_store(client(), store, owner).ingestion.inserted_keys) == 1


def test_invalid_bounds_fail_before_profile_request(service, owner):
    with patch('buhhu.integrations.gmail_reader.http.client.HTTPSConnection') as factory:
        with pytest.raises(PipelineReadError):
            read_into_store(client(), InboundStore(service), owner, max_messages=True)
        factory.assert_not_called()
