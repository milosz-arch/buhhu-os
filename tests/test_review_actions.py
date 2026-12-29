"""UI review context is checked inside the authoritative decision transaction."""

from uuid import uuid4

import pytest

from buhhu.bd.action_center import ActionCenter
from buhhu.bd.review_actions import submit_message_review
from buhhu.bd.service import BDService
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput
from buhhu.db import connect
from test_bd import account, held


@pytest.fixture
def review(service, owner):
    bd = BDService(service.database_url, tasks=service)
    bd.seed(owner)
    _, contact = account(bd, owner)
    draft = bd.draft(owner, contact['id'])
    item = ActionCenter(bd).snapshot(owner)['items'][0]
    context = {'task_id': item['task_id'], 'task_version': item['task_version'],
               'message_id': item['message']['message_id'], 'message_version': item['message']['version'],
               'message_digest': item['message']['digest'], 'decision': 'approve', 'reason': 'Exact fictional review'}
    return bd, draft, context


@pytest.mark.parametrize('decision,status', [('approve', 'approved'), ('reject', 'rejected'),
                                           ('changes_requested', 'changes_requested')])
def test_review_uses_existing_core_decision_without_creating_send_authority_from_the_view(review, owner, decision, status):
    bd, draft, context = review
    result = submit_message_review(bd, owner, **(context | {'decision': decision}))
    assert result['decision'] == decision
    assert bd.message(draft['message_id'])['status'] == status
    with connect(bd.database_url) as conn:
        grants = conn.execute('SELECT * FROM bd_approvals').fetchall()
        assert len(grants) == (1 if decision == 'approve' else 0)
        if grants:
            assert grants[0]['digest'] == context['message_digest']
            assert grants[0]['action'] == 'email.simulate_send'
        assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n'] == 0


@pytest.mark.parametrize('change', ['digest', 'task_id', 'task_version', 'message_version'])
def test_stale_or_mismatched_display_context_cannot_approve(review, owner, change):
    bd, draft, context = review
    if change == 'digest':
        context['message_digest'] = '0' * 64
    elif change == 'task_id':
        context['task_id'] = str(uuid4())
    elif change == 'task_version':
        context['task_version'] += 1
    else:
        context['message_version'] += 1
    with pytest.raises(Conflict):
        submit_message_review(bd, owner, **context)
    assert bd.message(draft['message_id'])['status'] == 'pending'
    with connect(bd.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM bd_approvals').fetchone()['n'] == 0


def test_message_revised_after_display_invalidates_the_old_review(review, owner):
    bd, draft, context = review
    bd.revise(owner, draft['message_id'], version=1, subject='Changed subject', body='Changed body', reason='New copy')
    with pytest.raises(Conflict):
        submit_message_review(bd, owner, **context)
    assert bd.message(draft['message_id'])['status'] == 'pending'


def test_core_task_changed_after_display_invalidates_the_old_review(review, owner):
    bd, draft, context = review
    task = bd.tasks.get(context['task_id'])
    bd.tasks.transition(owner, task['id'], 'cancelled', version=task['version'], reason='Withdraw task')
    with pytest.raises(Conflict):
        submit_message_review(bd, owner, **context)
    assert bd.message(draft['message_id'])['status'] == 'pending'


@pytest.mark.parametrize('field', ['task_id', 'task_version', 'message_id', 'message_version', 'message_digest'])
def test_bridge_never_falls_back_to_an_unbound_decision(review, owner, field):
    bd, _, context = review
    context[field] = None
    with pytest.raises(InvalidInput, match='Complete review context'):
        submit_message_review(bd, owner, **context)


@pytest.mark.parametrize('actor', [Actor('bd-drafter'), Actor('other', 'human')])
def test_bridge_does_not_authenticate_agents_as_founder(review, actor):
    bd, _, context = review
    with pytest.raises(Forbidden):
        submit_message_review(bd, actor, **context)


def test_repeated_submission_cannot_create_a_second_grant(review, owner):
    bd, _, context = review
    submit_message_review(bd, owner, **context)
    with pytest.raises(Conflict):
        submit_message_review(bd, owner, **context)
    with connect(bd.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM bd_approvals').fetchone()['n'] == 1


def test_mail_review_bridge_cannot_approve_terms_from_an_incomplete_document_preview(service, owner):
    bd = BDService(service.database_url, tasks=service)
    bd.seed(owner)
    _, _, meeting = held(bd, owner)
    terms = bd.terms(owner, meeting['meeting_id'], event_id='terms-for-review')
    message = bd.message(terms['message_id'])
    submitted = message['submitted']
    task = bd.tasks.get(submitted['task_id'])
    with pytest.raises(Conflict, match='Review context changed'):
        submit_message_review(bd, owner, task_id=task['id'], task_version=task['version'],
                              message_id=terms['message_id'], message_version=message['version'],
                              message_digest=submitted['digest'], decision='approve', reason='Mail-only review cannot approve ToB')
    assert bd.message(terms['message_id'])['status'] == 'pending'
    with connect(bd.database_url) as conn:
        assert not conn.execute('SELECT 1 FROM bd_approvals WHERE message_id=%s', (terms['message_id'],)).fetchone()
