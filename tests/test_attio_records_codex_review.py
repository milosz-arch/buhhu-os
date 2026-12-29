import pytest
from unittest.mock import Mock
from test_attio_records import client,wire,identity,schema,record,responses
from buhhu.integrations.attio_records import AttioRecordError


def test_duplicate_json_identity_keys_are_rejected(wire):
    raw=b'{"active":false,"active":true,"workspace_slug":"fictional","workspace_id":"00000000-0000-4000-8000-000000000001","scope":"object_configuration:read record_permission:read-write"}'
    r=Mock(status=200);r.read.return_value=raw
    wire.getresponse.side_effect=[r,*responses({'data':[]})]
    with pytest.raises(AttioRecordError,match='invalid_response'):client().find_company('company.invalid')
    assert wire.request.call_count==1


def test_duplicate_json_create_response_is_uncertain(wire):
    raw=b'{"data":null,"data":null}'
    r=Mock(status=200);r.read.return_value=raw
    wire.getresponse.side_effect=[*responses(identity(),schema('companies'),schema('people')),r]
    with pytest.raises(AttioRecordError,match='invalid_response') as error:
        client(write=True).create_company(domain='company.invalid',name='Synthetic company')
    assert error.value.uncertain is True


def test_deep_json_is_safe_error_not_recursion_exception(wire):
    r=Mock(status=200);r.read.return_value=b'{"nested":'+b'['*20000+b'0'+b']'*20000+b'}'
    wire.getresponse.return_value=r
    with pytest.raises(AttioRecordError,match='invalid_response'):client().find_company('company.invalid')


def test_read_only_record_scope_can_query_existing_record(wire):
    wire.getresponse.side_effect=responses(identity('object_configuration:read record_permission:read'),{'data':[record(domains=[{'domain':'company.invalid'}])]})
    assert client().find_company('company.invalid').created is False


def test_null_company_reference_does_not_create_person(wire):
    wire.getresponse.side_effect=responses(identity(),{'data':None})
    with pytest.raises(AttioRecordError,match='invalid_record_response'):
        client(write=True).create_person(email='buyer@company.invalid',first_name='Test',last_name='Person',full_name='Test Person',company_record_id='00000000-0000-4000-8000-000000000004')
    assert all(c.args[0]=='GET' for c in wire.request.call_args_list)
