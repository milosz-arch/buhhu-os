"""Isolated PostgreSQL and fake Attio only; no real provider connections."""
from copy import deepcopy
from unittest.mock import Mock, patch

import pytest

from buhhu.core import Actor, Conflict, Forbidden
from buhhu.db import connect
from buhhu.bd.apollo_recipient_onboarding import ApolloRecipientOnboarding
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.apollo_outreach_intake import ApolloOutreachIntake
from buhhu.integrations.attio_records import RecordReceipt
from test_attio_sync_intents import fake_client, WORKSPACE_ID, OBJECT_IDS, COMPANY_RECORD_ID, RECORD_ID
from test_apollo_draft_check import E, payload


@pytest.fixture
def onboarding(service, owner):
    client = fake_client()
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID,
        OBJECT_IDS['companies'], COMPANY_RECORD_ID, True)
    policy = ApolloRecipientPolicy(service, workspace_id=WORKSPACE_ID)
    runner = ApolloRecipientOnboarding(policy, client=client, enabled=True)
    args = dict(source_task_id=service.create(owner, title='Owned onboarding source')['id'],
        company=dict(domain='fictional.invalid', name='Fictional Company'),
        person=dict(email=E.recipient, first_name='Test', last_name='Person', full_name='Test Person'),
        reason='Owner create-or-link request')
    return runner, client, args


def test_create_company_person_and_paused_controls_no_authority(onboarding, service, owner):
    runner, client, args = onboarding
    result = runner.onboard(owner, **args)
    assert result['status'] == 'prepared' and result['state'] == 'paused'
    assert result['send_authorized'] is False
    client.create_company.assert_called_once_with(**args['company'])
    client.create_person.assert_called_once_with(**args['person'], company_record_id=COMPANY_RECORD_ID)
    assert runner.onboard(owner, **args) == result
    assert client.create_company.call_count == client.create_person.call_count == 1
    with connect(service.database_url) as conn:
        row = conn.execute('SELECT * FROM apollo_recipient_controls').fetchone()
        assert row['state'] == 'paused' and row['checks'] == {} and row['qualification_task_id'] is None
        for table in ('apollo_draft_reviews', 'apollo_review_recipients', 'apollo_send_grants', 'apollo_send_attempts'):
            assert conn.execute('SELECT count(*) AS n FROM ' + table).fetchone()['n'] == 0


def test_existing_provider_records_are_linked_without_writes(onboarding, owner):
    runner, client, args = onboarding
    client.find_company.return_value = RecordReceipt('companies', WORKSPACE_ID, OBJECT_IDS['companies'], COMPANY_RECORD_ID, False)
    client.find_person.return_value = RecordReceipt('people', WORKSPACE_ID, OBJECT_IDS['people'], RECORD_ID, False)
    assert runner.onboard(owner, **args)['state'] == 'paused'
    client.create_company.assert_not_called()
    client.create_person.assert_not_called()


def test_interrupted_after_company_resumes_without_another_create(onboarding, owner):
    runner, client, args = onboarding
    original = runner.sync.prepare
    def fail(*pos, **kwargs):
        if kwargs['object_slug'] == 'people': raise RuntimeError('Interrupted after company')
        return original(*pos, **kwargs)
    with patch.object(runner.sync, 'prepare', side_effect=fail):
        with pytest.raises(RuntimeError): runner.onboard(owner, **args)
    client.create_company.assert_called_once()
    client.create_person.assert_not_called()
    restarted = ApolloRecipientOnboarding(runner.policy, client=client, enabled=True)
    assert restarted.onboard(owner, **args)['state'] == 'paused'
    assert client.create_company.call_count == client.create_person.call_count == 1


@pytest.mark.parametrize('scope', ['company', 'person'])
def test_uncertain_outcome_stops_next_steps_and_only_explicit_read_reconciles(onboarding, owner, scope):
    runner, client, args = onboarding
    mutation = client.create_company if scope == 'company' else client.create_person
    mutation.side_effect = TimeoutError('private-provider-data')
    first = runner.onboard(owner, **args)
    assert first['stage'] == scope and first['status'] == 'uncertain'
    assert 'private-provider-data' not in str(first)
    assert runner.onboard(owner, **args) == first
    assert mutation.call_count == 1
    if scope == 'company': client.create_person.assert_not_called()
    receipt = RecordReceipt('companies' if scope == 'company' else 'people', WORKSPACE_ID,
        OBJECT_IDS['companies' if scope == 'company' else 'people'],
        COMPANY_RECORD_ID if scope == 'company' else RECORD_ID, False)
    finder = client.find_company if scope == 'company' else client.find_person
    finder.return_value = receipt
    key = first['company_sync_key' if scope == 'company' else 'person_sync_key']
    assert runner.reconcile_read_only(owner, key)['status'] == 'linked'
    assert runner.onboard(owner, **args)['state'] == 'paused'
    assert mutation.call_count == 1


@pytest.mark.parametrize('field', ['company_name', 'person_name', 'company_domain'])
def test_changed_data_rejected_without_additional_provider_calls(onboarding, owner, field):
    runner, client, args = onboarding
    runner.onboard(owner, **args)
    changed = deepcopy(args)
    if field == 'company_name': changed['company']['name'] = 'Changed company'
    elif field == 'person_name': changed['person']['full_name'] = 'Changed person'
    else: changed['company']['domain'] = 'other.invalid'
    before = list(client.mock_calls)
    with pytest.raises(Conflict): runner.onboard(owner, **changed)
    assert client.mock_calls == before


SECOND_PERSON = '99999999-9999-4999-8999-999999999999'


def second_person(args, service, owner, **company):
    changed = deepcopy(args)
    changed['source_task_id'] = service.create(owner, title='Second research')['id']
    changed['person'] = dict(email='second@company.invalid', first_name='Second', last_name='Person', full_name='Second Person')
    changed['company'].update(company)
    return changed


@pytest.mark.parametrize('same_source', [True, False])
def test_second_person_at_same_company_reuses_company_without_second_write(onboarding, service, owner, same_source):
    runner, client, args = onboarding
    first = runner.onboard(owner, **args)
    client.create_person.return_value = RecordReceipt('people', WORKSPACE_ID, OBJECT_IDS['people'], SECOND_PERSON, True)
    changed = second_person(args, service, owner)
    if same_source: changed['source_task_id'] = args['source_task_id']
    second = runner.onboard(owner, **changed)
    assert second['state'] == 'paused' and second['company_sync_key'] == first['company_sync_key']
    assert second['person_sync_key'] != first['person_sync_key']
    client.create_company.assert_called_once()
    assert client.create_person.call_count == 2
    assert runner.onboard(owner, **changed) == second
    assert client.create_company.call_count == 1 and client.create_person.call_count == 2


def test_second_person_with_other_company_name_conflicts_before_person_write(onboarding, service, owner):
    runner, client, args = onboarding
    runner.onboard(owner, **args)
    with pytest.raises(Conflict): runner.onboard(owner, **second_person(args, service, owner, name='Other name'))
    assert client.create_person.call_count == 1


def test_suppressed_company_blocks_second_person_before_provider(onboarding, service, owner):
    runner, client, args = onboarding
    first = runner.onboard(owner, **args)
    runner.policy.suppress(owner, first['person_sync_key'], scope='company', reason='Company opt out')
    before = list(client.mock_calls)
    with pytest.raises(Forbidden): runner.onboard(owner, **second_person(args, service, owner))
    assert client.mock_calls == before


@pytest.mark.parametrize('scope', ['company', 'contact'])
def test_suppression_blocks_before_any_client_call(onboarding, owner, scope):
    runner, client, args = onboarding
    result = runner.onboard(owner, **args)
    runner.policy.suppress(owner, result['person_sync_key'], scope=scope, reason='Owner stop')
    before = list(client.mock_calls)
    with pytest.raises(Forbidden): runner.onboard(owner, **args)
    assert client.mock_calls == before


def test_colliding_address_under_other_source_blocks_before_provider(onboarding, service, owner):
    runner, client, args = onboarding
    runner.onboard(owner, **args)
    changed = deepcopy(args)
    changed['source_task_id'] = service.create(owner, title='Different source')['id']
    changed['company']['domain'] = 'other.invalid'
    before = list(client.mock_calls)
    with pytest.raises(Conflict): runner.onboard(owner, **changed)
    assert client.mock_calls == before


def test_c3_intake_accepts_prepared_recipient(onboarding, owner):
    runner, client, args = onboarding
    result = runner.onboard(owner, **args)
    transport = Mock()
    transport.request_json.side_effect = [dict(id=E.user_id, team_id='5' * 24, email=E.sender),
        {'contact': dict(id=E.contact_id, email=E.recipient)}, payload()]
    intake = ApolloOutreachIntake(runner.policy, team_id='5' * 24, user_id=E.user_id,
        email_account_id=E.email_account_id, sender=E.sender, transport_factory=lambda target: transport)
    review = intake.prepare(owner, request_key='owner-draft', source_task_id=args['source_task_id'],
        person_sync_key=result['person_sync_key'], contact_id=E.contact_id,
        subject=E.subject, body_html=E.body_html, reason='Owner requested exact draft')
    assert review['status'] == 'prepared'
    transport.send_now.assert_not_called()


def test_owner_only_and_disabled_default(onboarding):
    runner, client, args = onboarding
    with pytest.raises(Forbidden): runner.onboard(Actor('other', 'human'), **args)
    disabled = ApolloRecipientOnboarding(runner.policy, client=client)
    with pytest.raises(Forbidden): disabled.onboard(Actor('buhhu', 'human'), **args)
    client.create_company.assert_not_called()
    client.create_person.assert_not_called()
