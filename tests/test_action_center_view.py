"""Tests for Indavio Action Center read-only presentation layer."""

import copy
import re
import pytest

from buhhu.bd.action_center_view import (
    SnapshotValidationError,
    render_action_center,
    ERR_INVALID_ROOT,
    ERR_UNSUPPORTED_SCHEMA,
    ERR_UNSUPPORTED_MODE,
    ERR_MISSING_KEY,
    ERR_UNKNOWN_KEY,
    ERR_FIELD_TYPE,
    ERR_INVALID_TIMESTAMP,
    ERR_LIMIT_EXCEEDED,
    ERR_DUPLICATE_TASK_ID,
    ERR_INVALID_UUID,
    ERR_INVALID_VERSION,
    ERR_INVALID_ENUM,
    ERR_INVALID_DIGEST,
    ERR_CONTROL_CHARS,
    ERR_STRING_LENGTH,
    ERR_INVALID_BLOCK_REASON,
)


def _make_valid_snapshot() -> dict:
    return {
        "schema_version": "action-center-view-1",
        "generated_at": "2026-10-28T16:00:00+00:00",
        "mode": "synthetic",
        "items": [
            {
                "task_id": "00000000-0000-4000-8000-000000000001",
                "task_version": 1,
                "category": "message_review",
                "state": "needs_review",
                "company_name": "Example Engineering",
                "company_domain": "example.invalid",
                "contact_name": "Fictional Buyer",
                "reason": "Technical founder outreach proposition.",
                "message": {
                    "message_id": "00000000-0000-4000-8000-000000000002",
                    "version": 1,
                    "digest": "a" * 64,
                    "sender": "founder@example.invalid",
                    "recipient": "buyer@example.invalid",
                    "subject": "Fictional Subject",
                    "body": "Hello World",
                },
                "sources": [
                    {"reference": "mock://research/1", "note": "Valid research evidence"}
                ],
                "block_reason": None,
            }
        ],
    }


def test_render_valid_minimal_snapshot():
    snap = _make_valid_snapshot()
    out = render_action_center(snap)
    assert "<!DOCTYPE html>" in out
    assert "Centrum decyzji" in out
    assert "Example Engineering" in out
    assert "Fictional Buyer" in out
    assert "Hello World" in out
    assert "mock://research/1" in out


def test_input_immutability():
    snap = _make_valid_snapshot()
    clone = copy.deepcopy(snap)
    render_action_center(snap)
    assert snap == clone


def test_empty_items_renders_empty_state():
    snap = _make_valid_snapshot()
    snap["items"] = []
    out = render_action_center(snap)
    assert "Brak zadań w centrum decyzji" in out
    assert '<div class="stat-value">0</div>' in out


def test_missing_or_unknown_root_keys():
    snap = _make_valid_snapshot()
    del snap["mode"]
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_MISSING_KEY

    snap = _make_valid_snapshot()
    snap["unexpected_key"] = 123
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_UNKNOWN_KEY


def test_unsupported_schema_or_mode():
    snap = _make_valid_snapshot()
    snap["schema_version"] = "action-center-view-2"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_UNSUPPORTED_SCHEMA

    snap = _make_valid_snapshot()
    snap["mode"] = "live"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_UNSUPPORTED_MODE


def test_invalid_timestamps():
    snap = _make_valid_snapshot()
    snap["generated_at"] = "not-a-timestamp"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_TIMESTAMP

    # Naive timestamp without timezone
    snap["generated_at"] = "2026-10-28T16:00:00"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_TIMESTAMP


def test_reject_bool_as_version():
    snap = _make_valid_snapshot()
    snap["items"][0]["task_version"] = True
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_VERSION

    snap = _make_valid_snapshot()
    snap["items"][0]["message"]["version"] = False
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_VERSION


def test_duplicate_task_id_rejected():
    snap = _make_valid_snapshot()
    item_2 = copy.deepcopy(snap["items"][0])
    snap["items"].append(item_2)
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_DUPLICATE_TASK_ID


def test_blocked_state_must_have_block_reason():
    snap = _make_valid_snapshot()
    snap["items"][0]["state"] = "blocked"
    snap["items"][0]["block_reason"] = None
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_BLOCK_REASON

    snap["items"][0]["block_reason"] = "Founder opted out on phone."
    out = render_action_center(snap)
    assert "Founder opted out on phone." in out
    assert "Powód blokady" in out


def test_non_blocked_state_must_have_null_block_reason():
    snap = _make_valid_snapshot()
    snap["items"][0]["state"] = "needs_review"
    snap["items"][0]["block_reason"] = "Should not be here"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_INVALID_BLOCK_REASON


def test_xss_escaping_across_all_fields():
    snap = _make_valid_snapshot()
    hostile = '<script>alert("xss")</script>&"\'<tag>'
    snap["items"][0]["company_name"] = hostile
    snap["items"][0]["reason"] = hostile
    snap["items"][0]["message"]["body"] = hostile
    snap["items"][0]["sources"][0]["note"] = hostile

    out = render_action_center(snap)
    assert "<script>" not in out
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in out
    # Verify no clickable links generated from mock://
    assert '<a href="mock://' not in out


def test_no_forbidden_active_elements():
    snap = _make_valid_snapshot()
    out = render_action_center(snap)
    # Ensure no forms, script tags, buttons or editable elements exist
    assert "<form" not in out
    assert "<input" not in out
    assert "<button" not in out
    assert "<script" not in out
    assert "<iframe" not in out
    assert "javascript:" not in out


def test_null_identities_render_distinct_markers():
    snap = _make_valid_snapshot()
    snap["items"][0]["company_name"] = None
    snap["items"][0]["company_domain"] = None
    snap["items"][0]["contact_name"] = None

    out = render_action_center(snap)
    assert "Firma nieznana" in out
    assert "Kontakt nieznany" in out


def test_control_character_rejection():
    snap = _make_valid_snapshot()
    snap["items"][0]["company_name"] = "Company\x00Name"
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_CONTROL_CHARS


def test_limits_enforced():
    snap = _make_valid_snapshot()
    # Exceed items
    item_template = snap["items"][0]
    snap["items"] = []
    for i in range(101):
        it = copy.deepcopy(item_template)
        it["task_id"] = f"{i:08x}-0000-4000-8000-000000000000"
        snap["items"].append(it)
    with pytest.raises(SnapshotValidationError) as exc:
        render_action_center(snap)
    assert exc.value.code == ERR_LIMIT_EXCEEDED
