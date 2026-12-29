"""Independent coverage of collector boundaries and the real offline chain."""
import base64

import pytest

from buhhu.integrations.gmail_read_collector import (
    MAX_SINGLE_RAW_CHARS, PipelineReadError, collect_gmail_read_batch,
)
from buhhu.integrations.inbound_pipeline import prepare_gmail_batch


class Client:
    def __init__(self, pages, raw=None):
        self.pages = iter(pages)
        self.raw = raw or {}
        self.calls = []

    def list_messages(self, **kwargs):
        self.calls.append(('list', kwargs))
        return next(self.pages)

    def get_raw_message(self, *, message_id):
        self.calls.append(('get', message_id))
        return self.raw.get(message_id, dict(id=message_id, raw=''))


def test_explicit_null_messages_is_invalid_before_fetching():
    client = Client([{'messages': None}])
    with pytest.raises(PipelineReadError, match='ERR_LIST_RESPONSE'):
        collect_gmail_read_batch(client)
    assert len(client.calls) == 1


def test_exact_total_encoded_budget_and_plus_one():
    raw = {str(i): dict(id=str(i), raw='A' * MAX_SINGLE_RAW_CHARS) for i in range(4)}
    page = {'messages': [{'id': str(i)} for i in range(4)]}
    assert len(collect_gmail_read_batch(Client([page], raw)).messages) == 4
    raw['last'] = dict(id='last', raw='A')
    page['messages'].append({'id': 'last'})
    with pytest.raises(PipelineReadError, match='ERR_RAW_BUDGET'):
        collect_gmail_read_batch(Client([page], raw))


def test_duplicate_pages_use_remaining_capacity_without_skipping_entries():
    client = Client([
        {'messages': [{'id': 'a'}, {'id': 'a'}], 'nextPageToken': 'next'},
        {'messages': [{'id': 'a'}, {'id': 'b'}], 'nextPageToken': 'last'},
        {'messages': [{'id': 'c'}], 'nextPageToken': 'future'},
    ])
    batch = collect_gmail_read_batch(client, max_pages=10, max_messages=3)
    assert [x.message_id for x in batch.messages] == ['a', 'b', 'c']
    assert batch.next_page_token == 'future' and not batch.complete
    assert client.calls == [
        ('list', dict(page_token=None, max_results=3)), ('get', 'a'),
        ('list', dict(page_token='next', max_results=2)), ('get', 'b'),
        ('list', dict(page_token='last', max_results=1)), ('get', 'c')]


def test_long_cycle_is_rejected_before_raw_for_cyclic_page():
    client = Client([{'nextPageToken': 'b'}, {'nextPageToken': 'c'},
                     {'messages': [{'id': 'private'}], 'nextPageToken': 'a'}])
    with pytest.raises(PipelineReadError, match='ERR_PAGE_CYCLE'):
        collect_gmail_read_batch(client, page_token='a', max_pages=10)
    assert all(call[0] == 'list' for call in client.calls)


@pytest.mark.parametrize('where', ['page', 'entry', 'raw'])
def test_container_subclasses_rejected(where):
    class Dict(dict):
        pass
    page = {'messages': [{'id': 'a'}]}
    raw = {'a': dict(id='a', raw='')}
    if where == 'page': page = Dict(page)
    elif where == 'entry': page['messages'][0] = Dict(page['messages'][0])
    else: raw['a'] = Dict(raw['a'])
    with pytest.raises(PipelineReadError):
        collect_gmail_read_batch(Client([page], raw))


def test_collected_records_feed_real_inbound_pipeline_and_replay():
    raw = b'From: sender@company.invalid\r\nSubject: fictional\r\n\r\nHello'
    encoded = base64.urlsafe_b64encode(raw).decode('ascii')
    client = Client([{'messages': [{'id': 'provider-id', 'threadId': 'list-hint'}]}],
                    {'provider-id': dict(id='provider-id', threadId='raw-thread', raw=encoded)})
    collected = collect_gmail_read_batch(client)
    responses = [dict(id=m.message_id, threadId=m.thread_id, raw=m.raw) for m in collected.messages]
    plan = prepare_gmail_batch('fictional-mailbox', responses, {})
    assert len(plan.candidates) == 1
    candidate = plan.candidates[0]
    assert candidate.event.raw_message == raw and candidate.parsed.subject == 'fictional'
    assert candidate.event.thread_id == 'raw-thread'
    committed = {candidate.event.event_key: candidate.event.raw_sha256}
    assert not prepare_gmail_batch('fictional-mailbox', responses, committed).candidates
