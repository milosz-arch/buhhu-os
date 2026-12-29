"""Structural validation augments, never replaces, persisted Core execution gates."""

import copy

import pytest

from buhhu.adapters import AdapterOutput
from buhhu.bd.service import BDService
from buhhu.core import InvalidInput
from buhhu.db import connect
from test_research_contract import _make_valid_fixture


@pytest.fixture
def bd(service, owner):
    result = BDService(service.database_url, tasks=service)
    result.seed(owner)
    return result


def completed_task(bd, owner, result, evidence, *, agent='bd-sweep'):
    class Fixture:
        def execute(self, task, *, idempotency_key):
            return AdapterOutput(copy.deepcopy(result), copy.deepcopy(evidence))
    bd.tasks.adapters['bd_sweep' if agent == 'bd-sweep' else 'mock_sweep'] = Fixture()
    task = bd.tasks.create(owner, title='Synthetic research contract fixture', approval_required=False)
    task = bd.tasks.assign(owner, task['id'], agent, version=task['version'], reason='Synthetic contract test')
    bd.tasks.execute(owner, task['id'])
    return bd.tasks.get(task['id'])


def test_valid_import_normalizes_record_but_preserves_original_core_provenance_and_no_authority(bd, owner):
    result, evidence = _make_valid_fixture()
    result['company'] = {'name': '  Original Company  ', 'domain': ' WWW.Example.INVALID. '}
    result['observations'] = ['  Original formatting\nretained  ']
    result['contact_authority'] = True  # extra claim is data, never a grant
    result['custom_provenance'] = {'collector': 'fictional', 'raw_score': 0.99}
    evidence[0]['reference'] = ' mock://evidence/original '
    evidence[0]['custom_metadata'] = {'trace': 'fictional'}
    task = completed_task(bd, owner, result, evidence)
    imported = bd.import_research(owner, task['id'], event_id='valid-import')
    company = bd.company(imported['company_id'])
    assert company['name'] == 'Original Company' and company['domain'] == 'example.invalid'
    assert company['research'] == task['result']
    assert company['sources'][0]['result'] == task['result']
    assert company['sources'][0]['evidence'] == task['evidence']
    assert bd.tasks.get(task['id'])['result'] == task['result']
    assert bd.tasks.get(task['id'])['evidence'] == task['evidence']
    assert bd.tasks.get(task['id'])['status'] == 'done'
    assert bd.tasks.get(task['id'])['approval'] == 'not_required'
    assert company['status'] == 'researched' and company['priority'] == 'watch'
    with connect(bd.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM bd_contacts').fetchone()['n'] == 0
        assert conn.execute('SELECT count(*) AS n FROM bd_approvals').fetchone()['n'] == 0
        assert conn.execute('SELECT count(*) AS n FROM bd_outbox').fetchone()['n'] == 0
    before = bd.company(imported['company_id'])
    assert bd.import_research(owner, task['id'], event_id='valid-import') == imported
    assert bd.company(imported['company_id']) == before


@pytest.mark.parametrize('bad', ['counterevidence', 'real_domain', 'real_evidence', 'false_identity', 'false_synthetic'])
def test_invalid_result_cannot_create_company_even_with_successful_core_execution(bd, owner, bad):
    result, evidence = _make_valid_fixture()
    if bad == 'counterevidence':
        result['counterevidence'] = []
    elif bad == 'real_domain':
        result['company']['domain'] = 'example.com'
    elif bad == 'real_evidence':
        evidence[0]['reference'] = 'https://example.invalid/source'
    elif bad == 'false_identity':
        result['identity_verified'] = False
    else:
        result['synthetic'] = False
    task = completed_task(bd, owner, result, evidence)
    with pytest.raises(InvalidInput, match='Invalid synthetic research: ERR_'):
        bd.import_research(owner, task['id'], event_id='invalid-import')
    with connect(bd.database_url) as conn:
        assert conn.execute('SELECT count(*) AS n FROM bd_companies').fetchone()['n'] == 0
    assert bd.tasks.get(task['id'])['status'] == 'review'


def test_structurally_valid_result_from_wrong_agent_does_not_bypass_core_origin_gate(bd, owner):
    result, evidence = _make_valid_fixture()
    task = completed_task(bd, owner, result, evidence, agent='mock-sweep')
    with pytest.raises(InvalidInput, match='verified synthetic Sweep'):
        bd.import_research(owner, task['id'], event_id='wrong-origin')


def test_structurally_valid_result_without_successful_receipt_is_not_imported(bd, owner):
    result, evidence = _make_valid_fixture()
    task = completed_task(bd, owner, result, evidence)
    with connect(bd.database_url) as conn:
        conn.execute("UPDATE executions SET status='failed' WHERE task_id=%s", (task['id'],))
    with pytest.raises(InvalidInput, match='persisted successful'):
        bd.import_research(owner, task['id'], event_id='missing-receipt')


def test_absent_service_fit_does_not_invent_priority_or_manual_intake_requirement(bd, owner):
    result, evidence = _make_valid_fixture()
    del result['service_fit']
    task = completed_task(bd, owner, result, evidence)
    imported = bd.import_research(owner, task['id'], event_id='unknown-fit')
    decision = bd.prioritize(owner, imported['company_id'])
    assert decision['priority'] == 'watch' and decision['contact_authority'] is False
    assert bd.tasks.get(task['id'])['status'] == 'done'
