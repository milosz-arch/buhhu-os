import json
from unittest.mock import Mock, patch

import pytest

from buhhu.integrations.attio_record_schema import REQUIRED_FIELDS
from buhhu.integrations.attio_records import AttioRecords, AttioRecordError

WORKSPACE = '00000000-0000-4000-8000-000000000001'
OBJECTS = {'companies': '00000000-0000-4000-8000-000000000002',
           'people': '00000000-0000-4000-8000-000000000003'}
RECORD = '00000000-0000-4000-8000-000000000004'
SCOPE = 'object_configuration:read record_permission:read-write'


def identity(scope=SCOPE):
    return dict(active=True, workspace_slug='fictional', workspace_id=WORKSPACE, scope=scope)


def schema(obj):
    return {'data': [dict(api_slug=slug, type=kind, is_unique=unique,
        is_multiselect=multi, is_writable=True, is_archived=False, is_required=False)
        for slug, (kind, unique, multi) in REQUIRED_FIELDS[obj].items()]}


def record(obj='companies', **values):
    return dict(id=dict(workspace_id=WORKSPACE, object_id=OBJECTS[obj], record_id=RECORD), values=values)


def client(*, write=False):
    return AttioRecords('fictional-token', workspace_slug='fictional',
        workspace_id=WORKSPACE, object_ids=OBJECTS, allow_writes=write)


def responses(*items):
    values = []
    for item in items:
        response = Mock(status=200)
        response.read.return_value = json.dumps(item).encode()
        values.append(response)
    return values


@pytest.fixture
def wire():
    with patch('buhhu.integrations.attio_records.http.client.HTTPSConnection') as factory:
        conn = factory.return_value
        yield conn


def test_query_existing_record_never_writes_or_returns_private_fields(wire):
    wire.getresponse.side_effect = responses(identity(), {'data': [record(
        domains=[{'domain': 'company.invalid'}], name=[{'value': 'Manual name'}],
        private_field='must-not-export')]})
    receipt = client().find_company('company.invalid')
    assert receipt.record_id == RECORD and not receipt.created
    assert 'private_field' not in repr(receipt)
    methods = [call.args[:2] for call in wire.request.call_args_list]
    assert methods == [('GET', '/v2/self'), ('POST', '/v2/objects/companies/records/query')]
    query = json.loads(wire.request.call_args.kwargs['body'])
    assert query == {'filter': {'domains': 'company.invalid'}, 'limit': 2, 'offset': 0}
    assert wire.close.call_count == 2


def test_company_create_sends_only_identity_and_name(wire):
    wire.getresponse.side_effect = responses(identity(), schema('companies'), schema('people'),
        {'data': record(domains=[{'domain': 'company.invalid'}])})
    receipt = client(write=True).create_company(domain='company.invalid', name='Fictional company')
    assert receipt.created
    assert wire.request.call_args.args == ('POST', '/v2/objects/companies/records')
    assert json.loads(wire.request.call_args.kwargs['body']) == {
        'data': {'values': {'domains': [{'domain': 'company.invalid'}], 'name': 'Fictional company'}}}


def test_default_write_disabled_before_mutation(wire):
    wire.getresponse.side_effect = responses(identity())
    with pytest.raises(AttioRecordError, match='writes_disabled'):
        client().create_company(domain='company.invalid', name='Fictional')
    assert wire.request.call_count == 1


def test_current_metadata_token_cannot_read_records(wire):
    wire.getresponse.side_effect = responses(identity('object_configuration:read'))
    with pytest.raises(AttioRecordError, match='missing_record_scope'):
        client().find_company('company.invalid')
    assert wire.request.call_count == 1


@pytest.mark.parametrize('case', ['workspace', 'inactive', 'schema', 'record_scope'])
def test_gate_failures_prevent_create(wire, case):
    who = identity()
    company_schema = schema('companies')
    if case == 'workspace': who['workspace_slug'] = 'other'
    if case == 'inactive': who['active'] = False
    if case == 'record_scope': who['scope'] = 'object_configuration:read record_permission:read'
    if case == 'schema': company_schema['data'][0]['is_unique'] = False
    wire.getresponse.side_effect = responses(who, company_schema, schema('people'))
    with pytest.raises(AttioRecordError):
        client(write=True).create_company(domain='company.invalid', name='Fictional')
    assert all(call.args[0] == 'GET' for call in wire.request.call_args_list)


@pytest.mark.parametrize('case', ['many', 'wrong_workspace', 'wrong_object', 'wrong_domain', 'missing_values'])
def test_bad_query_identity_never_reused(wire, case):
    data = record(domains=[{'domain': 'company.invalid'}])
    rows = [data]
    if case == 'many': rows *= 2
    if case == 'wrong_workspace': data['id']['workspace_id'] = OBJECTS['people']
    if case == 'wrong_object': data['id']['object_id'] = OBJECTS['people']
    if case == 'wrong_domain': data['values']['domains'][0]['domain'] = 'other.invalid'
    if case == 'missing_values': del data['values']
    wire.getresponse.side_effect = responses(identity(), {'data': rows})
    with pytest.raises(AttioRecordError): client().find_company('company.invalid')


@pytest.mark.parametrize('status', [301, 401, 403, 409, 429, 500])
def test_errors_do_not_follow_redirects_retry_or_expose_response(wire, status):
    wire.getresponse.side_effect = [*responses(identity(), schema('companies'), schema('people')),
                                   Mock(status=status)]
    with pytest.raises(AttioRecordError) as failure:
        client(write=True).create_company(domain='company.invalid', name='Private name')
    assert wire.request.call_count == 4
    assert 'Private name' not in str(failure.value)
    assert 'fictional-token' not in str(failure.value)
    assert failure.value.uncertain == (status in (429, 500))


def test_transport_failure_after_create_is_uncertain_and_never_retried(wire):
    wire.getresponse.side_effect = [*responses(identity(), schema('companies'), schema('people')),
                                   TimeoutError('private transport details')]
    with pytest.raises(AttioRecordError) as failure:
        client(write=True).create_company(domain='company.invalid', name='Fictional')
    assert failure.value.code == 'transport_failed' and failure.value.uncertain
    assert wire.request.call_count == 4
    assert wire.close.call_count == 4


def test_malformed_create_receipt_is_uncertain(wire):
    wire.getresponse.side_effect = responses(identity(), schema('companies'), schema('people'), {'data': None})
    with pytest.raises(AttioRecordError) as failure:
        client(write=True).create_company(domain='company.invalid', name='Fictional')
    assert failure.value.uncertain


def test_person_explicit_name_and_company_reference_without_overwriting_company(wire):
    wire.getresponse.side_effect = responses(identity(), {'data': record()}, identity(),
        schema('companies'), schema('people'),
        {'data': record('people', email_addresses=[{'email_address': 'buyer@company.invalid'}])})
    receipt = client(write=True).create_person(email='buyer@company.invalid', first_name='Fictional',
        last_name='Buyer', full_name='Fictional Buyer', company_record_id=RECORD)
    assert receipt.object_slug == 'people'
    values = json.loads(wire.request.call_args.kwargs['body'])['data']['values']
    assert set(values) == {'email_addresses', 'name', 'company'}
    assert values['name']['full_name'] == 'Fictional Buyer'
    assert values['company'] == [{'target_object': 'companies', 'target_record_id': RECORD}]
    assert [c.args[0] for c in wire.request.call_args_list] == ['GET'] * 5 + ['POST']


@pytest.mark.parametrize('domain', ['https://company.invalid', 'COMPANY.invalid', 'company.invalid/path',
    'company.invalid\n', 'company..invalid', 'company.invalid?x=1'])
def test_noncanonical_domain_never_causes_network_io(wire, domain):
    with pytest.raises(AttioRecordError): client().find_company(domain)
    wire.request.assert_not_called()
