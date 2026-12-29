from copy import deepcopy

import pytest

from buhhu.integrations.attio_record_schema import REQUIRED_FIELDS, inspect_record_schema


def schema():
    return {obj: [dict(api_slug=slug, type=kind, is_unique=unique,
                       is_multiselect=multi, is_writable=True, is_archived=False,
                       is_required=False)
                  for slug, (kind, unique, multi) in fields.items()]
            for obj, fields in REQUIRED_FIELDS.items()}


SCOPES = 'object_configuration:read record_permission:read-write'


def test_expected_schema_and_scopes_do_not_mutate_metadata():
    value = schema()
    original = deepcopy(value)
    assert inspect_record_schema(SCOPES, value)['ready']
    assert value == original


def test_current_metadata_only_token_blocks_record_sync():
    result = inspect_record_schema('object_configuration:read', schema())
    assert result['problems'] == ['missing_record_read_write']
    assert not result['ready']


@pytest.mark.parametrize('flag,value', [('type', 'text'), ('is_unique', False),
    ('is_multiselect', False), ('is_writable', False), ('is_archived', True)])
def test_identity_field_changes_fail_closed(flag, value):
    metadata = schema()
    metadata['companies'][0][flag] = value
    assert 'companies:domains:incompatible' in inspect_record_schema(SCOPES, metadata)['problems']


def test_unknown_required_field_is_blocking_but_private_label_not_returned():
    metadata = schema()
    metadata['people'].append(dict(api_slug='private-custom-label', type='text',
        is_required=True, is_writable=True, is_unique=False, is_archived=False, is_multiselect=False))
    result = inspect_record_schema(SCOPES, metadata)
    assert result['problems'] == ['people:unmapped_required_field']
    assert 'private-custom-label' not in str(result)


def test_duplicate_attributes_and_non_boolean_flags_are_invalid():
    metadata = schema()
    metadata['companies'].append(metadata['companies'][0])
    assert inspect_record_schema(SCOPES, metadata)['status'] == 'invalid_metadata'
    metadata = schema()
    metadata['people'][0]['is_writable'] = 1
    assert inspect_record_schema(SCOPES, metadata)['status'] == 'invalid_metadata'
