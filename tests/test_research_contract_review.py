"""Independent contribution review: limits, aliasing, safe types and authority."""

from dataclasses import FrozenInstanceError
import json
from unittest.mock import patch

import pytest

from buhhu.bd.research_contract import (
    ValidatedResearch, ResearchValidationError, validate_research_output,
    MAX_SERIALIZATION_BYTES, ERR_SERIALIZATION_SIZE_EXCEEDED, ERR_INVALID_TYPE,
)
from test_research_contract import _make_valid_fixture


def test_canonical_company_does_not_rewrite_aliased_extra_provenance():
    result, evidence = _make_valid_fixture()
    result['company'].update(name=' Original Name ', domain=' WWW.Example.invalid. ')
    result['original_company_metadata'] = result['company']
    evidence[0]['reference'] = ' mock://original/source '
    result['raw_evidence_snapshot'] = evidence
    validated = validate_research_output(result, evidence)
    assert validated.result['company'] == {'name': 'Original Name', 'domain': 'example.invalid'}
    assert validated.result['original_company_metadata'] == result['original_company_metadata']
    assert validated.result['raw_evidence_snapshot'] == evidence
    assert validated.evidence[0]['reference'] == 'mock://original/source'


def test_contact_authority_cannot_be_set_by_constructor_or_assignment():
    with pytest.raises(TypeError):
        ValidatedResearch({}, [], contact_authority=True)
    validated = ValidatedResearch({}, [])
    assert validated.contact_authority is False
    with pytest.raises(FrozenInstanceError):
        validated.contact_authority = True


def test_exact_serialized_byte_limit_and_one_beyond():
    result, evidence = _make_valid_fixture()
    result['padding'] = ''
    base_size = len(json.dumps({'result': result, 'evidence': evidence}, ensure_ascii=False).encode('utf-8'))
    result['padding'] = 'a' * (MAX_SERIALIZATION_BYTES - base_size)
    assert validate_research_output(result, evidence).result['padding'] == result['padding']
    result['padding'] += 'a'
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(result, evidence)
    assert exc.value.code == ERR_SERIALIZATION_SIZE_EXCEEDED


def test_escape_expansion_is_counted_by_actual_encoder():
    result, evidence = _make_valid_fixture()
    result['quoted'] = '\\' * 300000
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(result, evidence)
    assert exc.value.code == ERR_SERIALIZATION_SIZE_EXCEEDED


def test_exponentially_expanded_acyclic_graph_rejected_before_json_encoding():
    result, evidence = _make_valid_fixture()
    shared = ['x' * 4096]
    for _ in range(15):
        shared = [shared, shared]
    result['shared_graph'] = shared
    with patch.object(json.JSONEncoder, 'iterencode', side_effect=AssertionError('Should fail in preflight')):
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(result, evidence)
    assert exc.value.code == ERR_SERIALIZATION_SIZE_EXCEEDED


def test_container_subclasses_cannot_execute_custom_copy_or_iteration():
    class HostileDict(dict):
        def items(self):
            raise AssertionError('Must not invoke custom iteration')
        def __deepcopy__(self, memo):
            raise AssertionError('Must not invoke custom copy')
    result, evidence = _make_valid_fixture()
    result['extra'] = HostileDict(a=1)
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(result, evidence)
    assert exc.value.code == ERR_INVALID_TYPE


@pytest.mark.parametrize('value', [object(), {1, 2}, (1, 2), b'bytes', complex(1, 2)])
def test_non_json_values_fail_with_safe_codes(value):
    result, evidence = _make_valid_fixture()
    result['PRIVATE_CUSTOMER_TEXT'] = value
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(result, evidence)
    assert exc.value.code == ERR_INVALID_TYPE and 'PRIVATE' not in str(exc.value)


def test_invalid_unicode_and_huge_integer_fail_with_safe_codes():
    for value in ('\ud800', 10 ** 10000):
        result, evidence = _make_valid_fixture()
        result['extra'] = value
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(result, evidence)
        assert exc.value.code == ERR_INVALID_TYPE


def test_preserves_claim_whitespace_optional_fields_and_finite_numbers():
    result, evidence = _make_valid_fixture()
    result['observations'] = ['  Original observation\nwith formatting  ']
    result['optional_values'] = [None, True, False, 7, -3, 1.25, -0.0]
    result['service_fit'] = 'unknown_custom_service'
    result['contact_authority'] = True
    validated = validate_research_output(result, evidence)
    assert validated.result == result
    assert validated.contact_authority is False
