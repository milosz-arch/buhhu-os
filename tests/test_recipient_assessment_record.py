"""Real isolated PostgreSQL and protected loopback HTTP; no provider connections."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import patch

import pytest

from buhhu.core import Actor, Conflict, Forbidden, InvalidInput, NotFound, TaskService
from buhhu.db import connect
from buhhu.bd.apollo_draft_reviews import ApolloDraftReviews
from buhhu.bd.apollo_qualification_reviews import ApolloQualificationReviews
from buhhu.bd.apollo_recipient_policy import ApolloRecipientPolicy
from buhhu.bd.attio_sync_intents import AttioSyncIntents
from buhhu.bd.service import BDService, CHECKS
from buhhu.bd.sweep_lab import SweepLabResearch, AGENT, _canonical_assessment
from buhhu.integrations.attio_records import RecordReceipt
from test_apollo_draft_check import E, payload
from test_attio_sync_intents import (fake_client, prepare_company, prepare_person,
    WORKSPACE_ID, OBJECT_IDS, COMPANY_RECORD_ID)
from test_sweep_lab import record as company_record
from test_review_server import running, request, bootstrap


@pytest.fixture
def assessment(service, owner):
    source = service.create(owner, title='Owner recipient source')['id']
    saved = ApolloDraftReviews(service).prepare(owner, source_task_id=source, expected=E, provider_draft=payload())
    client = fake_client()
    client.create_company.return_value = RecordReceipt('companies', WORKSPACE_ID,
        OBJECT_IDS['companies'], COMPANY_RECORD_ID, True)
    sync = AttioSyncIntents(service, client=client, enabled=True)
    prepare_company(service, owner, client=client, source_task_id=source)
    sync.run_once(owner, 'req-comp-1')
    prepare_person(service, owner, client=client, source_task_id=source,
        fields=dict(email=E.recipient, first_name='Test', last_name='Person', full_name='Test Person',
                    company_record_id=COMPANY_RECORD_ID))
    sync.run_once(owner, 'req-person-1')
    policy = ApolloRecipientPolicy(service, workspace_id=WORKSPACE_ID)
    policy.prepare(owner, company_sync_key='req-comp-1', person_sync_key='req-person-1', reason='Fixture')
    policy.bind_review(owner, saved['review_id'], person_sync_key='req-person-1',
                       expected_digest=saved['digest'], reason='Fixture exact binding')
    record = dict(review_id=saved['review_id'], review_digest=saved['digest'], person_sync_key='req-person-1',
        checks=dict.fromkeys(CHECKS, True), sources={k: ['https://source.invalid/evidence'] for k in CHECKS},
        valid_until=(datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
        evidence=[dict(reference='https://source.invalid/evidence', note='<script>source text</script>')])
    return record, ApolloQualificationReviews(policy)


def decide(reviews, owner, record, *, decision='accept'):
    item = reviews.list_for_review(owner, record['review_id'])['items'][0]
    return reviews.decide(owner, review_id=record['review_id'], task_id=item['task_id'],
        task_version=item['task_version'], expected_digest=record['review_digest'],
        assessment_fingerprint=item['fingerprint'], decision=decision, reason='Owner reviewed evidence')


def task_count(service):
    with connect(service.database_url) as conn:
        return conn.execute('SELECT count(*) AS n FROM tasks').fetchone()['n']


def test_record_to_qualification_with_provenance_and_no_authority(service, owner, assessment):
    record, reviews = assessment
    sweep = SweepLabResearch(service)
    before = deepcopy(record)
    with patch('http.client.HTTPSConnection', side_effect=AssertionError('No provider HTTP')):
        item = sweep.record_assessment(owner, record)
        assert record == before
        assert item['status'] == 'review' and item['approval'] == 'pending'
        task = service.get(item['task_id'])
        assert task['owner_agent_id'] == 'sweep-lab'
        assert all(task['result'][key] is False for key in ('synthetic', 'contact_authority', 'send_authorized'))
        assert task['result']['recipient_eligibility']['schema_version'] == 'apollo-qualification-1'
        assert all(datetime.fromisoformat(e['captured_at']).tzinfo for e in task['evidence'])
        listed = reviews.list_for_review(owner, record['review_id'])['items']
        assert len(listed) == 1 and listed[0]['acceptable'] and not listed[0]['held']
        assert decide(reviews, owner, record)['decision'] == 'accept'
    with connect(service.database_url) as conn:
        control = conn.execute('SELECT * FROM apollo_recipient_controls').fetchone()
        assert control['state'] == 'paused' and str(control['qualification_task_id']) == item['task_id']
        assert control['qualification_fingerprint'] == listed[0]['fingerprint']
        assert all(control['checks'].values())
        receipt = conn.execute('SELECT * FROM executions WHERE task_id=%s', (item['task_id'],)).fetchone()
        assert receipt['status'] == 'succeeded' and receipt['result'] == task['result']
        assert receipt['evidence'] == task['evidence']
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_grants').fetchone()['n'] == 0
        assert conn.execute('SELECT count(*) AS n FROM apollo_send_attempts').fetchone()['n'] == 0
        assert conn.execute("SELECT count(*) AS n FROM agents WHERE id='sweep-lab'").fetchone()['n'] == 1


def test_reject_does_not_change_recipient_controls(service, owner, assessment):
    record, reviews = assessment
    with connect(service.database_url) as conn:
        before = conn.execute('SELECT * FROM apollo_recipient_controls').fetchone()
    item = SweepLabResearch(service).record_assessment(owner, record)
    decide(reviews, owner, record, decision='reject')
    assert service.get(item['task_id'])['approval'] == 'rejected'
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT * FROM apollo_recipient_controls').fetchone() == before


def test_identical_record_same_task_changed_record_new_task(service, owner, assessment):
    record, _ = assessment
    sweep = SweepLabResearch(service)
    first = sweep.record_assessment(owner, record)
    evidence = service.get(first['task_id'])['evidence']
    assert sweep.record_assessment(owner, deepcopy(record)) == first
    assert service.get(first['task_id'])['evidence'] == evidence
    changed = deepcopy(record)
    changed['evidence'][0]['note'] += ' corrected'
    assert sweep.record_assessment(owner, changed)['task_id'] != first['task_id']


@pytest.mark.parametrize('state', ['inbox', 'assigned', 'in_progress'])
def test_partial_assessment_resumes_same_task(service, owner, assessment, state):
    record, reviews = assessment
    service.register_agent(owner, AGENT)
    task = service.create(owner, title='Interrupted assessment', description=_canonical_assessment(record))
    if state != 'inbox':
        task = service.assign(owner, task['id'], AGENT['id'], version=task['version'], reason='Fixture')
    if state == 'in_progress':
        service.transition(owner, task['id'], 'in_progress', version=task['version'], reason='Fixture')
    before = task_count(service)
    item = SweepLabResearch(service).record_assessment(owner, record)
    assert item['task_id'] == str(task['id']) and item['status'] == 'review'
    assert task_count(service) == before
    assert reviews.list_for_review(owner, record['review_id'])['items'][0]['acceptable']


def test_two_identical_imports_create_one_assessment(service, owner, assessment):
    record, reviews = assessment
    sweep = SweepLabResearch(service)
    before = task_count(service)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: sweep.record_assessment(owner, record), range(2)))
    assert results[0] == results[1] and task_count(service) == before + 1
    assert len(reviews.list_for_review(owner, record['review_id'])['items']) == 1


@pytest.mark.parametrize('case', ['stale_digest', 'other_person', 'missing_binding', 'missing_review',
    'unknown_source', 'missing_boolean_source', 'wrong_checks', 'integer_boolean', 'wrong_sources',
    'naive_expiry', 'expired', 'duplicate_reference', 'extra_field', 'extra_evidence_field',
    'empty_evidence', 'long_note', 'long_reference', 'oversize', 'too_many_sources', 'empty_note'])
def test_bad_record_rejected_without_task(service, owner, assessment, case):
    record, _ = assessment
    record = deepcopy(record)
    if case == 'stale_digest': record['review_digest'] = '0' * 64
    elif case == 'other_person': record['person_sync_key'] = 'other-person'
    elif case == 'missing_binding':
        with connect(service.database_url) as conn: conn.execute('DELETE FROM apollo_review_recipients')
    elif case == 'missing_review': record['review_id'] = '00000000-0000-4000-8000-000000000099'
    elif case == 'unknown_source': record['sources']['identity'] = ['https://missing.invalid']
    elif case == 'missing_boolean_source': record['sources']['identity'] = []
    elif case == 'wrong_checks': record['checks'].pop('identity')
    elif case == 'integer_boolean': record['checks']['identity'] = 1
    elif case == 'wrong_sources': record['sources'].pop('identity')
    elif case == 'naive_expiry': record['valid_until'] = '2026-10-30T12:00:00'
    elif case == 'expired': record['valid_until'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    elif case == 'duplicate_reference': record['evidence'].append(deepcopy(record['evidence'][0]))
    elif case == 'extra_field': record['automatic_accept'] = True
    elif case == 'extra_evidence_field': record['evidence'][0]['captured_at'] = datetime.now(timezone.utc).isoformat()
    elif case == 'empty_evidence': record['evidence'] = []
    elif case == 'long_note': record['evidence'][0]['note'] = 'x' * 4001
    elif case == 'long_reference': record['evidence'][0]['reference'] = 'x' * 2001
    elif case == 'oversize':
        record['evidence'] = [dict(reference=f'source-{index}', note='x' * 4000) for index in range(40)]
        record['sources'] = {key: ['source-0'] for key in CHECKS}
    elif case == 'too_many_sources': record['sources']['identity'] *= 11
    elif case == 'empty_note': record['evidence'][0]['note'] = ''
    before = task_count(service)
    with pytest.raises((InvalidInput, Forbidden, Conflict, NotFound)):
        SweepLabResearch(service).record_assessment(owner, record)
    assert task_count(service) == before


def test_null_can_be_recorded_but_not_accepted(service, owner, assessment):
    record, reviews = assessment
    record['checks']['lawful_route'] = None
    record['sources']['lawful_route'] = []
    item = SweepLabResearch(service).record_assessment(owner, record)
    listed = reviews.list_for_review(owner, record['review_id'])['items'][0]
    assert listed['acceptable'] is False and listed['held'] is False
    with pytest.raises(Forbidden): decide(reviews, owner, record)
    assert service.get(item['task_id'])['approval'] == 'pending'


def test_non_owner_cannot_record_assessment(service, owner, assessment):
    record, _ = assessment
    before = task_count(service)
    with pytest.raises(Forbidden): SweepLabResearch(service).record_assessment(Actor('other', 'human'), record)
    assert task_count(service) == before


def test_assessment_not_listed_as_company_research_and_protected_form_escapes_it(service, owner, assessment):
    from buhhu.bd.apollo_runtime import ApolloRuntime
    from buhhu.bd.review_server import ReviewServer
    record, _ = assessment
    sweep = SweepLabResearch(service)
    company = sweep.record(owner, company_record())
    item = sweep.record_assessment(owner, record)
    assert [value['task_id'] for value in sweep.recent(owner)['items']] == [company['task_id']]
    with pytest.raises(NotFound): sweep.get(owner, item['task_id'])
    runtime = ApolloRuntime(service, expected_email=E.sender, team_id='5' * 24, attio_workspace_id=WORKSPACE_ID)
    server = ReviewServer(BDService(service.database_url, tasks=service), apollo_executor=runtime)
    with running(server), patch('http.client.HTTPSConnection', side_effect=AssertionError('No providers')):
        path = '/apollo-review?id=' + record['review_id']
        assert request(server, path=path)[0] == 403
        cookie = bootstrap(server)
        status, _, page = request(server, path=path, cookie=cookie)
        assert status == 200 and item['task_id'] in page and 'Ocena agenta do przeglądu' in page
        assert '&lt;script&gt;source text&lt;/script&gt;' in page and '<script>source text' not in page
        status, _, listing = request(server, path='/sweep-research', cookie=cookie)
        assert status == 200 and company['task_id'] in listing and item['task_id'] not in listing
        assert request(server, path='/sweep-research?task_id=' + item['task_id'], cookie=cookie)[0] == 404


def test_cli_parser_and_output_do_not_include_sources(service, owner, assessment, tmp_path):
    from buhhu.cli import parser
    from buhhu.bd.cli import run
    record, _ = assessment
    file = tmp_path / 'record.json'
    file.write_text(json.dumps(record), encoding='utf-8')
    args = parser().parse_args(['bd', 'assessment-record', '--file', str(file)])
    result = run(args, service, owner)
    assert set(result) == {'task_id', 'status', 'approval'}
    assert result['status'] == 'review' and result['approval'] == 'pending'
    assert 'source.invalid' not in json.dumps(result) and '<script>' not in json.dumps(result)


def test_assessment_audit_failure_rolls_back_record(service, owner, assessment):
    record, _ = assessment
    before = task_count(service)
    original = TaskService._event
    def fail(self, conn, actor, kind, *args, **kwargs):
        if kind == 'result_submitted': raise RuntimeError('Audit unavailable')
        return original(self, conn, actor, kind, *args, **kwargs)
    with patch.object(TaskService, '_event', fail):
        with pytest.raises(RuntimeError): SweepLabResearch(service).record_assessment(owner, record)
    assert task_count(service) == before


@pytest.mark.parametrize('captured', [None, '2026-10-30T12:00:00'])
def test_shared_validator_still_requires_aware_capture_time(service, owner, assessment, captured):
    from psycopg.types.json import Jsonb
    record, reviews = assessment
    item = SweepLabResearch(service).record_assessment(owner, record)
    evidence = service.get(item['task_id'])['evidence']
    if captured is None:
        evidence[0].pop('captured_at')
    else:
        evidence[0]['captured_at'] = captured
    # Keep the receipt equal so this specifically exercises shared validation,
    # rather than the earlier receipt-consistency guard retained in _load.
    with connect(service.database_url) as conn:
        conn.execute('UPDATE tasks SET evidence=%s WHERE id=%s', (Jsonb(evidence), item['task_id']))
        conn.execute('UPDATE executions SET evidence=%s WHERE task_id=%s', (Jsonb(evidence), item['task_id']))
    listed = reviews.list_for_review(owner, record['review_id'])['items'][0]
    assert listed['held'] is True and listed['acceptable'] is False
    with pytest.raises(InvalidInput):
        reviews.decide(owner, review_id=record['review_id'], task_id=item['task_id'],
            task_version=service.get(item['task_id'])['version'], expected_digest=record['review_digest'],
            assessment_fingerprint='0' * 64, decision='accept', reason='Fixture invalid capture')
