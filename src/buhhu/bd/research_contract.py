"""Validation module for the synthetic Sweep research output contract.

Standard library only; zero side-effects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any, Final

__all__ = [
    "ValidatedResearch",
    "ResearchValidationError",
    "validate_research_output",
    "SCHEMA_VERSION",
    "ERR_INVALID_TYPE",
    "ERR_CIRCULAR_REFERENCE",
    "ERR_MAX_DEPTH_EXCEEDED",
    "ERR_SERIALIZATION_SIZE_EXCEEDED",
    "ERR_NON_FINITE_NUMBER",
    "ERR_UNSUPPORTED_SCHEMA",
    "ERR_SYNTHETIC_REQUIRED",
    "ERR_IDENTITY_NOT_VERIFIED",
    "ERR_COMPANY_INVALID",
    "ERR_DOMAIN_INVALID",
    "ERR_CLAIM_LIST_INVALID",
    "ERR_EVIDENCE_INVALID",
    "ERR_LIMIT_EXCEEDED",
]

SCHEMA_VERSION: Final[str] = "bd-research-1"
MAX_SERIALIZATION_BYTES: Final[int] = 512 * 1024  # 512 KiB
MAX_CONTAINER_DEPTH: Final[int] = 20
MAX_LIST_ENTRIES: Final[int] = 100

DOMAIN_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^[a-z0-9](?:[a-z0-9.-]{0,180}[a-z0-9])?\.invalid$"
)
MOCK_REF_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^mock://[A-Za-z0-9_./:-]+$"
)

# Stable, safe error code strings
ERR_INVALID_TYPE: Final[str] = "ERR_INVALID_TYPE"
ERR_CIRCULAR_REFERENCE: Final[str] = "ERR_CIRCULAR_REFERENCE"
ERR_MAX_DEPTH_EXCEEDED: Final[str] = "ERR_MAX_DEPTH_EXCEEDED"
ERR_SERIALIZATION_SIZE_EXCEEDED: Final[str] = "ERR_SERIALIZATION_SIZE_EXCEEDED"
ERR_NON_FINITE_NUMBER: Final[str] = "ERR_NON_FINITE_NUMBER"
ERR_UNSUPPORTED_SCHEMA: Final[str] = "ERR_UNSUPPORTED_SCHEMA"
ERR_SYNTHETIC_REQUIRED: Final[str] = "ERR_SYNTHETIC_REQUIRED"
ERR_IDENTITY_NOT_VERIFIED: Final[str] = "ERR_IDENTITY_NOT_VERIFIED"
ERR_COMPANY_INVALID: Final[str] = "ERR_COMPANY_INVALID"
ERR_DOMAIN_INVALID: Final[str] = "ERR_DOMAIN_INVALID"
ERR_CLAIM_LIST_INVALID: Final[str] = "ERR_CLAIM_LIST_INVALID"
ERR_EVIDENCE_INVALID: Final[str] = "ERR_EVIDENCE_INVALID"
ERR_LIMIT_EXCEEDED: Final[str] = "ERR_LIMIT_EXCEEDED"


class ResearchValidationError(ValueError):
    """Raised when research output fails contract validation or boundary limits."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ValidatedResearch:
    result: dict
    evidence: list[dict]
    contact_authority: bool = field(default=False, init=False)


def _preflight_validate_json_types_and_bounds(root: Any) -> None:
    """Bound expanded JSON before encoding, using O(depth) traversal storage.

    The internal result/evidence envelope has depth zero; each input root has
    container depth one. Scalars do not add container depth. Count a safe lower
    bound on serialized bytes while visiting aliases by value, so an acyclic DAG
    cannot expand exponentially before its eventual size rejection.
    """
    minimum_bytes = 0
    active = set()
    stack = [(iter(((None, root),)), -1, None, False)]

    def count(amount):
        nonlocal minimum_bytes
        minimum_bytes += amount
        if minimum_bytes > MAX_SERIALIZATION_BYTES:
            raise ResearchValidationError(ERR_SERIALIZATION_SIZE_EXCEEDED)

    def text_bytes(text):
        if len(text) > MAX_SERIALIZATION_BYTES:
            raise ResearchValidationError(ERR_SERIALIZATION_SIZE_EXCEEDED)
        try:
            return len(text.encode('utf-8'))
        except UnicodeError:
            raise ResearchValidationError(ERR_INVALID_TYPE) from None

    while stack:
        iterator, parent_depth, parent_id, is_dict = stack[-1]
        try:
            key, node = next(iterator)
        except StopIteration:
            stack.pop()
            if parent_id is not None:
                active.remove(parent_id)
            continue
        if is_dict:
            if type(key) is not str:
                raise ResearchValidationError(ERR_INVALID_TYPE)
            count(3 + text_bytes(key))  # key quotes and colon, excluding spaces
        kind = type(node)
        if kind in (dict, list):
            depth = parent_depth + 1
            if depth > MAX_CONTAINER_DEPTH:
                raise ResearchValidationError(ERR_MAX_DEPTH_EXCEEDED)
            node_id = id(node)
            if node_id in active:
                raise ResearchValidationError(ERR_CIRCULAR_REFERENCE)
            count(2 + max(0, len(node) - 1))  # braces/brackets and commas
            active.add(node_id)
            children = iter(node.items()) if kind is dict else ((None, item) for item in node)
            stack.append((children, depth, node_id, kind is dict))
        elif kind is str:
            count(2 + text_bytes(node))
        elif kind is float:
            if not math.isfinite(node):
                raise ResearchValidationError(ERR_NON_FINITE_NUMBER)
            count(1)
        elif kind is bool:
            count(4 if node else 5)
        elif node is None:
            count(4)
        elif kind is int:
            count(1)
        else:
            raise ResearchValidationError(ERR_INVALID_TYPE)


def _bounded_json_copy(payload):
    """Count actual UTF-8 output incrementally, then copy JSON paths by value."""
    size = 0
    chunks = []
    try:
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False)
        for text in encoder.iterencode(payload):
            chunk = text.encode('utf-8')
            size += len(chunk)
            if size > MAX_SERIALIZATION_BYTES:
                raise ResearchValidationError(ERR_SERIALIZATION_SIZE_EXCEEDED)
            chunks.append(chunk)
        # Unlike deepcopy, JSON copy does not retain aliases between company and
        # extra provenance: canonicalizing one path must not rewrite another.
        return json.loads(b''.join(chunks))
    except ResearchValidationError:
        raise
    except (ValueError, TypeError, UnicodeError, OverflowError):
        raise ResearchValidationError(ERR_INVALID_TYPE) from None


def _canonicalize_company_name(name: Any) -> str:
    if not isinstance(name, str):
        raise ResearchValidationError(ERR_COMPANY_INVALID)
    cleaned = name.strip()
    if not cleaned:
        raise ResearchValidationError(ERR_COMPANY_INVALID)
    return cleaned


def _canonicalize_domain(domain: Any) -> str:
    if not isinstance(domain, str):
        raise ResearchValidationError(ERR_DOMAIN_INVALID)
    cleaned = domain.strip().lower()
    cleaned = cleaned.rstrip(".")
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    if not DOMAIN_REGEX.fullmatch(cleaned):
        raise ResearchValidationError(ERR_DOMAIN_INVALID)
    return cleaned


def _canonicalize_mock_reference(reference: Any) -> str:
    if not isinstance(reference, str):
        raise ResearchValidationError(ERR_EVIDENCE_INVALID)
    cleaned = reference.strip()
    if not MOCK_REF_REGEX.fullmatch(cleaned):
        raise ResearchValidationError(ERR_EVIDENCE_INVALID)
    return cleaned


def _validate_claim_list(claims: Any) -> None:
    if not isinstance(claims, list) or len(claims) == 0:
        raise ResearchValidationError(ERR_CLAIM_LIST_INVALID)
    if len(claims) > MAX_LIST_ENTRIES:
        raise ResearchValidationError(ERR_LIMIT_EXCEEDED)
    for item in claims:
        if not isinstance(item, str) or not item.strip():
            raise ResearchValidationError(ERR_CLAIM_LIST_INVALID)


def validate_research_output(result: dict, evidence: list[dict]) -> ValidatedResearch:
    """Validate and canonicalize synthetic research output according to contract bd-research-1.

    Args:
        result: The research result dictionary.
        evidence: The list of supporting evidence dictionaries.

    Returns:
        ValidatedResearch with defensive copies, canonicalized fields, and contact_authority=False.

    Raises:
        ResearchValidationError: On any contract violation, schema error, or boundary excess.
    """
    if type(result) is not dict or type(evidence) is not list:
        raise ResearchValidationError(ERR_INVALID_TYPE)

    # 1. Structural preflight: check types, depth, finite numbers, and circular references
    combined_payload = {"result": result, "evidence": evidence}
    _preflight_validate_json_types_and_bounds(combined_payload)

    # 2/3. Bound actual encoding and create independent JSON-value copies.
    copied = _bounded_json_copy(combined_payload)
    result_copy = copied['result']
    evidence_copy = copied['evidence']

    # 4. Validate schema version and required literal booleans
    if result_copy.get("schema_version") != SCHEMA_VERSION:
        raise ResearchValidationError(ERR_UNSUPPORTED_SCHEMA)

    synthetic_flag = result_copy.get("synthetic")
    if not isinstance(synthetic_flag, bool) or synthetic_flag is not True:
        raise ResearchValidationError(ERR_SYNTHETIC_REQUIRED)

    identity_flag = result_copy.get("identity_verified")
    if not isinstance(identity_flag, bool) or identity_flag is not True:
        raise ResearchValidationError(ERR_IDENTITY_NOT_VERIFIED)

    # 5. Validate and canonicalize company
    company = result_copy.get("company")
    if not isinstance(company, dict):
        raise ResearchValidationError(ERR_COMPANY_INVALID)
    if "name" not in company or "domain" not in company:
        raise ResearchValidationError(ERR_COMPANY_INVALID)

    company["name"] = _canonicalize_company_name(company["name"])
    company["domain"] = _canonicalize_domain(company["domain"])

    # 6. Validate required claim lists
    _validate_claim_list(result_copy.get("observations"))
    _validate_claim_list(result_copy.get("assumptions"))
    _validate_claim_list(result_copy.get("counterevidence"))

    # 7. Validate evidence list
    if len(evidence_copy) == 0:
        raise ResearchValidationError(ERR_EVIDENCE_INVALID)
    if len(evidence_copy) > MAX_LIST_ENTRIES:
        raise ResearchValidationError(ERR_LIMIT_EXCEEDED)

    for item in evidence_copy:
        if not isinstance(item, dict):
            raise ResearchValidationError(ERR_EVIDENCE_INVALID)
        if "reference" not in item or "note" not in item or "synthetic" not in item:
            raise ResearchValidationError(ERR_EVIDENCE_INVALID)

        item["reference"] = _canonicalize_mock_reference(item["reference"])

        note = item["note"]
        if not isinstance(note, str) or not note.strip():
            raise ResearchValidationError(ERR_EVIDENCE_INVALID)

        ev_synthetic = item["synthetic"]
        if not isinstance(ev_synthetic, bool) or ev_synthetic is not True:
            raise ResearchValidationError(ERR_SYNTHETIC_REQUIRED)

    return ValidatedResearch(
        result=result_copy,
        evidence=evidence_copy,
    )
