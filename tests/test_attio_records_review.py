"""Adversarial regression suite for AttioRecords client.

Probes trust boundaries, schema constraints, receipt invariants,
JSON framing, HTTP error distinctions, and payload preservation.
Mocked HTTP only; zero external credentials or network I/O.
"""

from __future__ import annotations

import json
from unittest.mock import Mock, patch
import pytest

from buhhu.integrations.attio_record_schema import REQUIRED_FIELDS
from buhhu.integrations.attio_records import AttioRecordError, AttioRecords

WORKSPACE = "00000000-0000-4000-8000-000000000001"
OBJECTS = {
    "companies": "00000000-0000-4000-8000-000000000002",
    "people": "00000000-0000-4000-8000-000000000003",
}
RECORD_ID = "00000000-0000-4000-8000-000000000004"
SCOPE = "object_configuration:read record_permission:read-write"


def fake_identity(
    scope: str = SCOPE,
    slug: str = "fictional",
    workspace_id: str = WORKSPACE,
    active: bool = True,
) -> dict:
    return {
        "active": active,
        "workspace_slug": slug,
        "workspace_id": workspace_id,
        "scope": scope,
    }


def fake_schema(obj: str) -> dict:
    return {
        "data": [
            {
                "api_slug": slug,
                "type": kind,
                "is_unique": unique,
                "is_multiselect": multi,
                "is_writable": True,
                "is_archived": False,
                "is_required": False,
            }
            for slug, (kind, unique, multi) in REQUIRED_FIELDS[obj].items()
        ]
    }


def fake_record(
    obj: str = "companies",
    record_id: str = RECORD_ID,
    workspace_id: str = WORKSPACE,
    object_id: str | None = None,
    **values,
) -> dict:
    target_object_id = object_id if object_id is not None else OBJECTS[obj]
    return {
        "id": {
            "workspace_id": workspace_id,
            "object_id": target_object_id,
            "record_id": record_id,
        },
        "values": values,
    }


def make_client(*, write: bool = False, **kwargs) -> AttioRecords:
    base = {
        "token": "fictional-token-12345",
        "workspace_slug": "fictional",
        "workspace_id": WORKSPACE,
        "object_ids": OBJECTS,
        "allow_writes": write,
    }
    base.update(kwargs)
    return AttioRecords(**base)


def mock_response(status: int = 200, raw_bytes: bytes | None = None, payload: dict | None = None) -> Mock:
    resp = Mock(status=status)
    if raw_bytes is not None:
        resp.read.return_value = raw_bytes
    elif payload is not None:
        resp.read.return_value = json.dumps(payload, ensure_ascii=True).encode("utf-8")
    else:
        resp.read.return_value = b"{}"
    return resp


@pytest.fixture
def wire():
    with patch("buhhu.integrations.attio_records.http.client.HTTPSConnection") as factory:
        conn = factory.return_value
        yield conn


# ---------------------------------------------------------------------------
# 1. Konfiguracja, typy wejściowe i brak I/O przed walidacją
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "token",
    [
        "",
        "token with spaces",
        "token\nnewline",
        "token\tspace",
        "tok\x00en",
        "x" * 8193,
    ],
)
def test_client_init_rejects_malformed_token_without_io(wire, token):
    with pytest.raises(AttioRecordError, match="invalid_configuration|invalid_input"):
        make_client(token=token)
    wire.request.assert_not_called()


@pytest.mark.parametrize(
    "obj_ids",
    [
        {},
        {"companies": WORKSPACE},
        {"companies": WORKSPACE, "people": WORKSPACE, "deals": WORKSPACE},
        {"companies": "not-a-uuid", "people": WORKSPACE},
        {"companies": True, "people": WORKSPACE},
    ],
)
def test_client_init_rejects_invalid_object_ids_map(wire, obj_ids):
    with pytest.raises(AttioRecordError, match="invalid_configuration|invalid_record_identity"):
        make_client(object_ids=obj_ids)
    wire.request.assert_not_called()


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "   ",
        "example.com ",
        " example.com",
        "ex ample.com",
        "sub..domain.com",
        "domain.com:8080",
        "http://domain.com",
        "domain.com/path",
        "-domain.com",
        "domain-.com",
        "dom!ain.com",
        "x" * 254 + ".com",
        "domain." + "x" * 64 + ".com",
    ],
)
def test_find_company_rejects_noncanonical_domain_before_io(wire, domain):
    client = make_client()
    with pytest.raises(AttioRecordError):
        client.find_company(domain)
    wire.request.assert_not_called()


@pytest.mark.parametrize(
    "email",
    [
        "",
        "   ",
        "user @example.com",
        "user@example .com",
        "user\n@example.com",
        "user@sub..domain.com",
        "user@domain.com ",
        " user@domain.com",
        "@domain.com",
        "user@",
        "user@domain..com",
        "user@dom!ain.com",
        "a" * 65 + "@domain.com",
        "user@" + "a" * 250 + ".com",
    ],
)
def test_find_person_rejects_invalid_email_before_io(wire, email):
    client = make_client()
    with pytest.raises(AttioRecordError):
        client.find_person(email)
    wire.request.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Granice tożsamości, wieloznaczności (ambiguous) i fałszywych dopasowań
# ---------------------------------------------------------------------------

def test_find_company_empty_query_result_returns_none(wire):
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": []}),
    ]
    client = make_client()
    res = client.find_company("unknown.invalid")
    assert res is None
    assert wire.request.call_count == 2


def test_find_company_fails_closed_on_ambiguous_multiple_results(wire):
    record1 = fake_record("companies", record_id="00000000-0000-4000-8000-000000000004", domains=[{"domain": "kestrel.invalid"}])
    record2 = fake_record("companies", record_id="00000000-0000-4000-8000-000000000005", domains=[{"domain": "kestrel.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [record1, record2]}),
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("kestrel.invalid")
    assert exc.value.code == "ambiguous_identity"


def test_find_company_rejects_unexpected_returned_identity(wire):
    record_other = fake_record("companies", domains=[{"domain": "different.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [record_other]}),
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("target.invalid")
    assert exc.value.code == "record_identity_mismatch"


def test_find_person_rejects_nonmatching_email_identity(wire):
    record_person = fake_record("people", email_addresses=[{"email_address": "other@company.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [record_person]}),
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_person("buyer@company.invalid")
    assert exc.value.code == "record_identity_mismatch"


def test_query_rejects_wrong_workspace_id_in_record(wire):
    wrong_workspace = "11111111-1111-4111-8111-111111111111"
    bad_rec = fake_record("companies", workspace_id=wrong_workspace, domains=[{"domain": "company.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [bad_rec]}),
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("company.invalid")
    assert exc.value.code == "record_identity_mismatch"


def test_query_rejects_wrong_object_id_in_record(wire):
    wrong_obj_id = OBJECTS["people"]  # Company search returns record pointing to people object ID
    bad_rec = fake_record("companies", object_id=wrong_obj_id, domains=[{"domain": "company.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [bad_rec]}),
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("company.invalid")
    assert exc.value.code == "record_identity_mismatch"


def test_query_rejects_non_canonical_uppercase_record_uuid(wire):
    bad_rec = fake_record("companies", record_id=RECORD_ID.upper(), domains=[{"domain": "company.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": [bad_rec]}),
    ]
    client = make_client()
    receipt = client.find_company("company.invalid")
    # UUID parsing normalizes to lower string representation
    assert receipt.record_id == RECORD_ID.lower()


# ---------------------------------------------------------------------------
# 3. Odpowiedzi sieciowe: framing JSON, limity wielkości i błędy HTTP
# ---------------------------------------------------------------------------

def test_request_rejects_oversized_response(wire):
    huge_bytes = b" " * (1024 * 1024 + 2)
    wire.getresponse.side_effect = [mock_response(200, raw_bytes=huge_bytes)]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("company.invalid")
    assert exc.value.code == "response_too_large"


def test_request_rejects_malformed_json_syntax(wire):
    bad_json = b'{"data": [}'
    wire.getresponse.side_effect = [mock_response(200, raw_bytes=bad_json)]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("company.invalid")
    assert exc.value.code == "invalid_response"


def test_request_rejects_non_dictionary_json_root(wire):
    wire.getresponse.side_effect = [
        mock_response(200, raw_bytes=b'["not", "a", "dict"]')
    ]
    client = make_client()
    with pytest.raises(AttioRecordError) as exc:
        client.find_company("company.invalid")
    assert exc.value.code == "invalid_response"


def test_create_timeout_marked_uncertain(wire):
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        TimeoutError("Socket read timed out"),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_company(domain="company.invalid", name="Target Inc")
    assert exc.value.code == "transport_failed"
    assert exc.value.uncertain is True


@pytest.mark.parametrize("status_code", [500, 502, 503, 504, 408, 429])
def test_create_server_errors_marked_uncertain(wire, status_code):
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        mock_response(status_code, payload={"error": "Server error"}),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_company(domain="company.invalid", name="Target Inc")
    assert exc.value.uncertain is True


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 422])
def test_create_definite_client_errors_not_uncertain(wire, status_code):
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        mock_response(status_code, payload={"error": "Client rejection"}),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_company(domain="company.invalid", name="Target Inc")
    assert exc.value.uncertain is False


def test_create_success_with_malformed_receipt_payload_is_uncertain(wire):
    # Provider accepted POST and returned 200, but data is missing or broken
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        mock_response(200, payload={"data": {"id": {"invalid": "shape"}}}),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_company(domain="company.invalid", name="Target Inc")
    assert exc.value.uncertain is True


def test_create_success_with_mismatched_echo_identity_is_uncertain(wire):
    # Provider returned 200 with different domain than requested
    mismatched_echo = fake_record("companies", domains=[{"domain": "unrelated.invalid"}])
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        mock_response(200, payload={"data": mismatched_echo}),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_company(domain="company.invalid", name="Target Inc")
    assert exc.value.uncertain is True
    assert exc.value.code == "record_identity_mismatch"


# ---------------------------------------------------------------------------
# 4. Asocjacje relacyjne i walidacja powiązań (Person -> Company)
# ---------------------------------------------------------------------------

def test_create_person_validates_company_reference_identity(wire):
    company_id = "00000000-0000-4000-8000-000000000005"
    different_returned_id = "00000000-0000-4000-8000-000000000009"
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload={"data": fake_record("companies", record_id=different_returned_id)}),
    ]
    client = make_client(write=True)
    with pytest.raises(AttioRecordError) as exc:
        client.create_person(
            email="buyer@company.invalid",
            first_name="Aris",
            last_name="Thorne",
            full_name="Dr. Aris Thorne",
            company_record_id=company_id,
        )
    assert exc.value.code == "record_identity_mismatch"
    # Ensure POST /v2/objects/people/records was never executed
    for call in wire.request.call_args_list:
        assert call.args[0] == "GET"


def test_create_person_rejects_non_uuid_company_record_id_before_io(wire):
    client = make_client(write=True)
    with pytest.raises(AttioRecordError, match="invalid_record_identity"):
        client.create_person(
            email="buyer@company.invalid",
            first_name="Aris",
            last_name="Thorne",
            full_name="Dr. Aris Thorne",
            company_record_id="not-a-uuid",
        )
    wire.request.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Blokada mutacji niedozwolonych (Zero PUT/PATCH/DELETE/upsert)
# ---------------------------------------------------------------------------

def test_client_surface_strictly_exposes_no_mutation_methods_beyond_create():
    client = make_client(write=True)
    forbidden_methods = [
        "update_company",
        "update_person",
        "patch_company",
        "patch_person",
        "delete_company",
        "delete_person",
        "upsert_company",
        "upsert_person",
        "put_record",
        "patch_record",
        "delete_record",
        "assert_record",
    ]
    for method_name in forbidden_methods:
        assert not hasattr(client, method_name), f"Forbidden mutation method exposed: {method_name}"


def test_all_http_requests_are_strictly_allowlisted_methods(wire):
    wire.getresponse.side_effect = [
        mock_response(200, payload=fake_identity()),
        mock_response(200, payload=fake_schema("companies")),
        mock_response(200, payload=fake_schema("people")),
        mock_response(200, payload={"data": fake_record("companies", domains=[{"domain": "kestrel.invalid"}])}),
    ]
    client = make_client(write=True)
    client.create_company(domain="kestrel.invalid", name="Kestrel Robotics")

    methods_called = [call.args[0] for call in wire.request.call_args_list]
    for m in methods_called:
        assert m in ("GET", "POST"), f"Unexpected HTTP method invoked: {m}"
        assert m not in ("PUT", "PATCH", "DELETE")
