"""Tests for synthetic Sweep research output contract validation."""

import copy
import math
import pytest

from buhhu.bd.research_contract import (
    ResearchValidationError,
    ValidatedResearch,
    validate_research_output,
    SCHEMA_VERSION,
    ERR_INVALID_TYPE,
    ERR_CIRCULAR_REFERENCE,
    ERR_MAX_DEPTH_EXCEEDED,
    ERR_SERIALIZATION_SIZE_EXCEEDED,
    ERR_NON_FINITE_NUMBER,
    ERR_UNSUPPORTED_SCHEMA,
    ERR_SYNTHETIC_REQUIRED,
    ERR_IDENTITY_NOT_VERIFIED,
    ERR_COMPANY_INVALID,
    ERR_DOMAIN_INVALID,
    ERR_CLAIM_LIST_INVALID,
    ERR_EVIDENCE_INVALID,
    ERR_LIMIT_EXCEEDED,
)


def _make_valid_fixture() -> tuple[dict, list[dict]]:
    result = {
        "schema_version": "bd-research-1",
        "synthetic": True,
        "company": {"name": "Fictional Company", "domain": "example.invalid"},
        "identity_verified": True,
        "service_fit": "technical_recruitment",
        "observations": ["Fictional open technical role"],
        "assumptions": ["External recruitment demand is unknown"],
        "counterevidence": ["No actual buying intent verified"],
    }
    evidence = [
        {
            "reference": "mock://sweep/company/example",
            "note": "Fictional evidence",
            "synthetic": True,
        }
    ]
    return result, evidence


def test_valid_fixture_passes():
    res_in, ev_in = _make_valid_fixture()
    validated = validate_research_output(res_in, ev_in)
    assert isinstance(validated, ValidatedResearch)
    assert validated.contact_authority is False
    assert validated.result["company"]["name"] == "Fictional Company"
    assert validated.result["company"]["domain"] == "example.invalid"
    assert validated.result["service_fit"] == "technical_recruitment"
    assert validated.evidence[0]["reference"] == "mock://sweep/company/example"


def test_input_output_independence_and_immutability():
    res_in, ev_in = _make_valid_fixture()
    res_in["company"]["name"] = "  Leading And Trailing  "
    res_in["company"]["domain"] = "  WWW.Sub.Example.invalid...  "
    ev_in[0]["reference"] = "  mock://sweep/ref/1  "

    res_clone = copy.deepcopy(res_in)
    ev_clone = copy.deepcopy(ev_in)

    validated = validate_research_output(res_in, ev_in)

    # Input structures must remain untouched
    assert res_in == res_clone
    assert ev_in == ev_clone

    # Output structures must reflect canonicalization
    assert validated.result["company"]["name"] == "Leading And Trailing"
    assert validated.result["company"]["domain"] == "sub.example.invalid"
    assert validated.evidence[0]["reference"] == "mock://sweep/ref/1"

    # Mutating the validated copy does not mutate the inputs
    validated.result["observations"].append("New observation")
    assert "New observation" not in res_in["observations"]


def test_preserves_extra_provenance_and_metadata():
    res_in, ev_in = _make_valid_fixture()
    res_in["extra_provenance"] = {"collector_id": "sweep-99", "score": 42}
    ev_in[0]["extra_audit"] = "immutable-trace"

    validated = validate_research_output(res_in, ev_in)
    assert validated.result["extra_provenance"] == {"collector_id": "sweep-99", "score": 42}
    assert validated.evidence[0]["extra_audit"] == "immutable-trace"


def test_contact_authority_always_false_even_if_claimed():
    res_in, ev_in = _make_valid_fixture()
    res_in["contact_authority"] = True
    validated = validate_research_output(res_in, ev_in)
    assert validated.contact_authority is False


def test_optional_service_fit():
    res_in, ev_in = _make_valid_fixture()
    del res_in["service_fit"]
    validated = validate_research_output(res_in, ev_in)
    assert "service_fit" not in validated.result


def test_missing_or_invalid_schema_version():
    res_in, ev_in = _make_valid_fixture()
    res_in["schema_version"] = "bd-research-2"
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_UNSUPPORTED_SCHEMA

    del res_in["schema_version"]
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_UNSUPPORTED_SCHEMA


def test_synthetic_and_identity_verified_strict_boolean():
    for field, err_code in [
        ("synthetic", ERR_SYNTHETIC_REQUIRED),
        ("identity_verified", ERR_IDENTITY_NOT_VERIFIED),
    ]:
        res_in, ev_in = _make_valid_fixture()
        res_in[field] = False
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == err_code

        res_in[field] = "true"  # String representation rejected
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == err_code

        res_in[field] = 1  # Integer representation rejected
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == err_code


def test_company_name_and_domain_canonicalization_and_validation():
    res_in, ev_in = _make_valid_fixture()

    # Empty company name
    res_in["company"]["name"] = "   "
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_COMPANY_INVALID

    # Invalid domains: real URLs, emails, non-.invalid TLDs
    invalid_domains = [
        "https://example.com",
        "user@example.invalid",
        "example.com",
        "company.org",
        ".invalid",
        "-start.invalid",
        "end-.invalid",
        "http://mock",
    ]
    for bad_dom in invalid_domains:
        res_in["company"]["name"] = "Valid Name"
        res_in["company"]["domain"] = bad_dom
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == ERR_DOMAIN_INVALID


def test_evidence_reference_validation():
    res_in, ev_in = _make_valid_fixture()
    invalid_refs = [
        "https://example.com/ref",
        "file:///tmp/evidence",
        "mock://",
        "mock:// invalid whitespace",
        "not-a-mock-scheme",
    ]
    for bad_ref in invalid_refs:
        ev_in[0]["reference"] = bad_ref
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == ERR_EVIDENCE_INVALID


def test_empty_or_blank_claim_lists():
    for field in ("observations", "assumptions", "counterevidence"):
        res_in, ev_in = _make_valid_fixture()
        res_in[field] = []  # Empty list
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == ERR_CLAIM_LIST_INVALID

        res_in[field] = ["Valid text", "   "]  # Blank entry
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == ERR_CLAIM_LIST_INVALID

        res_in[field] = ["Valid text", 123]  # Non-string item
        with pytest.raises(ResearchValidationError) as exc:
            validate_research_output(res_in, ev_in)
        assert exc.value.code == ERR_CLAIM_LIST_INVALID


def test_claim_list_and_evidence_exact_limit_and_limit_plus_one():
    # Exactly 100 claims allowed, 101 rejected
    res_in, ev_in = _make_valid_fixture()
    res_in["observations"] = [f"Claim {i}" for i in range(100)]
    assert validate_research_output(res_in, ev_in)

    res_in["observations"].append("Claim 101")
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_LIMIT_EXCEEDED

    # Exactly 100 evidence entries allowed, 101 rejected
    res_in, ev_in = _make_valid_fixture()
    single_ev = ev_in[0]
    ev_in_100 = [copy.deepcopy(single_ev) for _ in range(100)]
    assert validate_research_output(res_in, ev_in_100)

    ev_in_101 = [copy.deepcopy(single_ev) for _ in range(101)]
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in_101)
    assert exc.value.code == ERR_LIMIT_EXCEEDED


def test_non_finite_float_rejection():
    res_in, ev_in = _make_valid_fixture()
    res_in["meta_score"] = float("nan")
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_NON_FINITE_NUMBER

    res_in["meta_score"] = float("inf")
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_NON_FINITE_NUMBER


def test_payload_size_limit_and_unicode_bytes():
    res_in, ev_in = _make_valid_fixture()
    # 512 KiB limit = 524,288 bytes
    # Create large unicode string that exceeds 512 KiB in UTF-8
    res_in["heavy_observation"] = "ą" * 300000  # 600,000 bytes
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_SERIALIZATION_SIZE_EXCEEDED


def test_nesting_depth_limit_and_limit_plus_one():
    res_in, ev_in = _make_valid_fixture()

    # Construct nested structure of depth 20 (permitted)
    curr = nested_ok = {}
    for _ in range(18):
        curr["child"] = {}
        curr = curr["child"]
    curr["leaf"] = "ok"
    res_in["nested"] = nested_ok
    assert validate_research_output(res_in, ev_in)

    # Depth 21 (rejected)
    curr["child"] = {"too_deep": True}
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_MAX_DEPTH_EXCEEDED


def test_circular_reference_rejected():
    res_in, ev_in = _make_valid_fixture()
    cycle = {}
    cycle["self"] = cycle
    res_in["cycle"] = cycle
    with pytest.raises(ResearchValidationError) as exc:
        validate_research_output(res_in, ev_in)
    assert exc.value.code == ERR_CIRCULAR_REFERENCE


def test_repeated_acyclic_shared_reference_accepted():
    """A Directed Acyclic Graph (DAG) with shared sub-objects must not be flagged as circular."""
    res_in, ev_in = _make_valid_fixture()
    shared_obj = {"shared_key": "shared_val"}
    res_in["branch_a"] = shared_obj
    res_in["branch_b"] = shared_obj

    validated = validate_research_output(res_in, ev_in)
    assert validated.result["branch_a"] == {"shared_key": "shared_val"}
    assert validated.result["branch_b"] == {"shared_key": "shared_val"}
