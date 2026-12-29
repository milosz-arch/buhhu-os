"""Owner-run Sweep Lab record → Core task/receipt → panel. PostgreSQL; no network."""
import copy
from types import SimpleNamespace

import pytest

from buhhu.bd.sweep_lab import SweepLabResearch, SCHEMA
from buhhu.core import Actor, Forbidden, InvalidInput
from buhhu.db import connect


def record(**changes):
    value = {
        'schema_version': SCHEMA, 'mode': 'single_company', 'rubric': 'founding_v1.1',
        'research_date': '2026-10-30', 'company': 'Fictional Robotics', 'domain': 'fictional-robotics.example',
        'headquarters': 'Ghent, Belgium', 'sector': 'Robotics software', 'funding_stage': 'Series A',
        'funding_amount': 'EUR 12m', 'funding_date': '2026-03', 'employee_count': 45, 'engineering_headcount': 28,
        'technical_roles': [{'title': 'Senior ML Engineer', 'location': 'Ghent', 'url': 'https://jobs.fictional-robotics.example/ml'}],
        'velocity_status': 'NOT_MEASURED', 'internal_ta_status': 'NO INTERNAL TA IDENTIFIED IN SOURCES CHECKED',
        'ta_sources_checked': ['Official team page', 'Careers page'], 'lead_types': ['CLIENT — HYPOTHESIS'],
        'classification': 'INVESTIGATE', 'priority_score': 62, 'score_components': {'A': 18, 'B': 12, 'C': 10, 'D': 14, 'E': 8},
        'verified_facts': [{'text': 'Series A announced in March 2026', 'source_ids': ['S1']}],
        'counterevidence': [{'text': 'People lead may own recruiting', 'source_ids': ['S2']}],
        'inferences': [{'text': 'A first recruiter could help scale ML hiring', 'source_ids': []}],
        'sources': [
            {'id': 'S1', 'url': 'https://fictional-robotics.example/news/series-a', 'publisher': 'Company blog',
             'source_class': 1, 'observed_at': '2026-10-30', 'caveat': None},
            {'id': 'S2', 'url': 'https://fictional-robotics.example/team', 'publisher': 'Company team page',
             'source_class': 1, 'observed_at': '2026-10-30', 'caveat': 'Role titles only'}],
        'gaps': ['Hiring velocity not measured'], 'next_action': 'Verify TA ownership with founder'}
    value.update(changes)
    return value


def test_record_creates_reviewable_core_task_without_contact_or_send(service, owner):
    sweep = SweepLabResearch(service)
    item = sweep.record(owner, record())
    assert item['status'] == 'review' and item['approval'] == 'pending'
    assert item['classification'] == 'INVESTIGATE' and item['priority_score'] == 62
    assert not item['contact_authority'] and not item['send_authorized']
    assert [e['reference'] for e in item['evidence']] == [s['url'] for s in record()['sources']]
    assert all(e.get('captured_at') for e in item['evidence'])
    with connect(service.database_url) as conn:
        receipt = conn.execute("SELECT agent_id, status, result FROM executions").fetchone()
        assert receipt['agent_id'] == 'sweep-lab' and receipt['status'] == 'succeeded'
        assert receipt['result']['synthetic'] is False
        for table in ('apollo_recipient_controls', 'apollo_send_grants', 'apollo_send_attempts', 'bd_contacts'):
            assert conn.execute('SELECT count(*) AS n FROM ' + table).fetchone()['n'] == 0


def test_identical_record_is_idempotent_and_changed_record_is_new(service, owner):
    sweep = SweepLabResearch(service)
    first = sweep.record(owner, record())
    assert sweep.record(owner, record())['task_id'] == first['task_id']
    second = sweep.record(owner, record(priority_score=70))
    assert second['task_id'] != first['task_id']
    items = sweep.recent(owner, domain='fictional-robotics.example')['items']
    assert {i['task_id'] for i in items} == {first['task_id'], second['task_id']}
    assert sweep.recent(owner, domain='other.example')['items'] == []


def test_partially_recorded_task_resumes_without_duplicate(service, owner):
    sweep = SweepLabResearch(service)
    from buhhu.bd.sweep_lab import AGENT, _canonical
    service.register_agent(owner, AGENT)
    service.create(owner, title='Interrupted', description=_canonical(record()), approval_required=True)
    item = sweep.record(owner, record())
    assert item['status'] == 'review'
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM tasks WHERE owner_agent_id='sweep-lab'").fetchone()['n'] == 1


def bad(change):
    value = record()
    change(value)
    return value


@pytest.mark.parametrize('broken', [
    bad(lambda r: r.pop('gaps')),
    bad(lambda r: r.update(extra=1)),
    bad(lambda r: r.update(domain='Fictional-Robotics.example')),
    bad(lambda r: r.update(classification='HOT LEAD')),
    bad(lambda r: r.update(priority_score=101)),
    bad(lambda r: r['verified_facts'].append({'text': 'Unsourced fact', 'source_ids': []})),
    bad(lambda r: r['counterevidence'].append({'text': 'x', 'source_ids': ['S9']})),
    bad(lambda r: r['sources'][0].update(url='javascript:alert(1)')),
    bad(lambda r: r['sources'][1].update(id='S1')),
    bad(lambda r: r.update(sources=[], verified_facts=[], counterevidence=[])),
    bad(lambda r: r.update(research_date='30.10.2026')),
    bad(lambda r: r.update(company='Bad\x00name')),
])
def test_invalid_records_are_rejected_before_any_task(service, owner, broken):
    with pytest.raises(InvalidInput):
        SweepLabResearch(service).record(owner, broken)
    with connect(service.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM tasks').fetchone()['n'] == 0


def test_non_owner_cannot_record_or_read(service, owner):
    sweep = SweepLabResearch(service)
    item = sweep.record(owner, record())
    intruder = Actor('intruder', 'human')
    with pytest.raises(Forbidden):
        sweep.record(intruder, record(priority_score=1))
    with pytest.raises(Forbidden):
        sweep.get(intruder, item['task_id'])


def test_cli_records_and_lists(service, owner, tmp_path):
    import json
    from buhhu.bd.cli import run
    path = tmp_path / 'sweep.json'
    path.write_text(json.dumps(record()), encoding='utf-8')
    saved = run(SimpleNamespace(bd_command='sweep-record', file=str(path)), service, owner)
    assert saved['classification'] == 'INVESTIGATE' and saved['status'] == 'review'
    listed = run(SimpleNamespace(bd_command='sweep-list', domain=None), service, owner)
    assert [i['task_id'] for i in listed['items']] == [saved['task_id']]


def test_panel_lists_and_escapes_research_without_network(service, owner):
    from unittest.mock import patch
    from buhhu.bd.review_server import ReviewServer
    from buhhu.bd.service import BDService
    from test_review_server import running, request, bootstrap
    hostile = record(company='<script>alert(1)</script> Robotics')
    hostile['counterevidence'][0]['text'] = '<img src=x onerror=alert(1)>'
    item = SweepLabResearch(service).record(owner, hostile)
    server = ReviewServer(BDService(service.database_url, tasks=service))
    with running(server), patch('http.client.HTTPSConnection', side_effect=AssertionError('No network')):
        assert request(server, path='/sweep-research')[0] == 403
        cookie = bootstrap(server)
        status, _, listing = request(server, path='/sweep-research', cookie=cookie)
        assert status == 200 and item['task_id'] in listing and '<script>' not in listing
        status, _, page = request(server, path='/sweep-research?task_id=' + item['task_id'], cookie=cookie)
        assert status == 200 and '&lt;img src=x' in page and '<img' not in page
        assert 'Nie jest zgodą na kontakt' in page
        assert request(server, path='/sweep-research?task_id=x&other=1', cookie=cookie)[0] == 400
        assert request(server, path='/apollo-reviews', cookie=cookie)[2].count('/sweep-research') == 1
