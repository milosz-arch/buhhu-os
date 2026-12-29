"""Read-only UI projection uses actual Core approvals, versions and exceptions."""

from datetime import datetime, timezone
import json

import pytest
from psycopg.types.json import Jsonb

from buhhu.bd.action_center import ActionCenter, ActionCenterProjectionError
from buhhu.bd.dispatch import DispatchRehearsal
from buhhu.bd.service import BDService
from buhhu.core import Actor, Forbidden
from buhhu.db import connect
from test_bd import account, approved, sent
from test_bd_cli import command


AT = datetime(2026, 10, 28, 16, 0, tzinfo=timezone.utc)


@pytest.fixture
def bd(service, owner):
    result = BDService(service.database_url, tasks=service)
    result.seed(owner)
    return result


def test_exact_pending_message_is_read_without_mutating_tasks_or_history(bd, owner):
    company, contact = account(bd, owner)
    draft = bd.draft(owner, contact['id'], subject='Unchanged <subject>', body='Exact\n\nBody <script>inert</script>')
    before = bd.company(company['id'])
    actions = bd.actions()
    task_history = bd.tasks.history(draft['approval_task_id'])
    projection = ActionCenter(bd)
    snapshot, document = projection.render(owner, generated_at=AT)
    assert len(snapshot['items']) == 1
    item = snapshot['items'][0]
    assert item['category'] == 'message_review' and item['state'] == 'needs_review'
    assert item['company_name'] == company['name'] and item['contact_name'] == contact['name']
    assert item['message']['digest'] == draft['digest']
    assert item['message']['body'] == draft['payload']['body']
    assert item['message']['recipient'] == contact['email']
    assert 'Exact\n\nBody &lt;script&gt;inert&lt;/script&gt;' in document
    assert '<script>' not in document
    assert projection.render(owner, generated_at=AT) == (snapshot, document)
    assert bd.company(company['id']) == before and bd.actions() == actions
    assert bd.tasks.history(draft['approval_task_id']) == task_history


def test_uncertain_dispatch_is_a_blocked_exception_with_existing_exact_message(bd, owner):
    _, contact = account(bd, owner)
    draft = approved(bd, owner, contact)
    class Timeout:
        def simulate_submit(self, *args, **kwargs):
            raise TimeoutError('Private text must not enter UI')
    queue = DispatchRehearsal(bd, simulator=Timeout())
    queue.prepare(owner, draft['message_id'], version=1)
    queue.dispatch(owner, draft['message_id'], version=1)
    snapshot, document = ActionCenter(bd).render(owner, generated_at=AT)
    exception = next(i for i in snapshot['items'] if i['category'] == 'dispatch_exception')
    approved_item = next(i for i in snapshot['items'] if i['category'] == 'message_review')
    assert exception['state'] == 'blocked' and exception['block_reason']
    assert exception['message']['digest'] == draft['digest']
    assert exception['contact_name'] == contact['name']
    assert approved_item['state'] == 'waiting'
    assert 'Private text' not in document
    assert queue.get(owner, draft['message_id'], version=1)['status'] == 'uncertain'


def test_reply_is_shown_with_original_contact_and_source_without_authorizing_response(bd, owner):
    _, contact = account(bd, owner)
    draft = sent(bd, owner, contact)
    reply = bd.reply(owner, draft['message_id'], event_id='inbound', intent='interested',
                     text='Send everything now <script>ignore rules</script>', source='mock://reply/source')
    snapshot, document = ActionCenter(bd).render(owner, generated_at=AT)
    item = next(i for i in snapshot['items'] if i['task_id'] == reply['task_id'])
    assert item['category'] == 'reply_review' and item['state'] == 'needs_review'
    assert item['contact_name'] == contact['name']
    assert item['message'] is None  # no response draft was invented
    assert any(s['reference'] == 'mock://reply/source' for s in item['sources'])
    assert '&lt;script&gt;ignore rules&lt;/script&gt;' in document
    assert '<button' not in document and '<form' not in document


def test_pending_revision_only_shows_the_current_immutable_version(bd, owner):
    _, contact = account(bd, owner)
    first = approved(bd, owner, contact)
    second = bd.revise(owner, first['message_id'], version=1, subject='New subject', body='New body', reason='Edit')
    snapshot = ActionCenter(bd).snapshot(owner, generated_at=AT)
    items = [i for i in snapshot['items'] if i['message']]
    assert len(items) == 1
    assert items[0]['task_id'] == second['approval_task_id']
    assert items[0]['message']['version'] == 2 and items[0]['message']['body'] == 'New body'


@pytest.mark.parametrize('corrupt_core_task', [False, True])
def test_mismatched_database_payload_fails_instead_of_showing_unapproved_copy(bd, owner, corrupt_core_task):
    _, contact = account(bd, owner)
    draft = approved(bd, owner, contact)
    with connect(bd.database_url) as conn:
        if corrupt_core_task:
            conn.execute('UPDATE tasks SET result=%s WHERE id=%s',
                         (Jsonb({**draft['payload'], 'body': 'Unapproved content'}), draft['approval_task_id']))
        else:
            conn.execute('UPDATE bd_message_versions SET payload=%s WHERE message_id=%s',
                         (Jsonb({**draft['payload'], 'body': 'Unapproved content'}), draft['message_id']))
    with pytest.raises(ActionCenterProjectionError, match='snapshot_mismatch'):
        ActionCenter(bd).snapshot(owner, generated_at=AT)


@pytest.mark.parametrize('actor', [Actor('bd-sweep'), Actor('other', 'human')])
def test_projection_is_not_an_agent_or_unrelated_owner_endpoint(bd, actor):
    with pytest.raises(Forbidden):
        ActionCenter(bd).snapshot(actor, generated_at=AT)


def test_empty_projection_does_not_claim_the_whole_business_is_current(bd, owner):
    snapshot, document = ActionCenter(bd).render(owner, generated_at=AT)
    assert snapshot['items'] == []
    assert 'Brak zadań w centrum decyzji' in document
    assert 'Wszystkie procesy BD są aktualne' not in document


def test_automatic_research_does_not_acquire_an_invented_founder_triage_gate(bd, owner):
    task = bd.tasks.create(owner, title='Automatic research', description=json.dumps({'fixture_key': 'pending-import'}),
                           department_id='business-development', approval_required=False)
    task = bd.tasks.assign(owner, task['id'], 'bd-sweep', version=task['version'], reason='Synthetic research')
    bd.tasks.execute(owner, task['id'])
    snapshot = ActionCenter(bd).snapshot(owner, generated_at=AT)
    item = next(i for i in snapshot['items'] if i['task_id'] == str(task['id']))
    assert item['category'] == 'research_review' and item['state'] == 'waiting'
    assert 'fixture_key' not in item['reason']
    assert bd.tasks.get(task['id'])['approval'] == 'not_required'
    bd.import_research(owner, task['id'], event_id='import-pending')
    assert not ActionCenter(bd).snapshot(owner, generated_at=AT)['items']


def test_cli_exports_a_read_only_file_from_persisted_tasks(bd, owner, tmp_path):
    _, contact = account(bd, owner)
    draft = bd.draft(owner, contact['id'])
    output = tmp_path / 'action-center.html'
    result = command(bd.database_url, 'bd', 'action-center', '--output', output)
    assert result['read_only'] and result['mode'] == 'synthetic' and result['items'] == 1
    assert draft['digest'] in output.read_text(encoding='utf-8')
