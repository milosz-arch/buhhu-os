"""Indavio Action Center read-only presentation layer.

Renders an authorized action-center-view-1 projection into a standalone HTML document.
Standard library only; zero side-effects.
"""

from __future__ import annotations

import datetime
import html
import re
from typing import Any, Final

__all__ = [
    "SnapshotValidationError",
    "render_action_center",
    "SCHEMA_VERSION",
    "ALLOWED_MODES",
    "ALLOWED_CATEGORIES",
    "ALLOWED_STATES",
    "ERR_INVALID_ROOT",
    "ERR_UNSUPPORTED_SCHEMA",
    "ERR_UNSUPPORTED_MODE",
    "ERR_MISSING_KEY",
    "ERR_UNKNOWN_KEY",
    "ERR_FIELD_TYPE",
    "ERR_INVALID_TIMESTAMP",
    "ERR_LIMIT_EXCEEDED",
    "ERR_DUPLICATE_TASK_ID",
    "ERR_INVALID_UUID",
    "ERR_INVALID_VERSION",
    "ERR_INVALID_ENUM",
    "ERR_INVALID_DIGEST",
    "ERR_CONTROL_CHARS",
    "ERR_STRING_LENGTH",
    "ERR_INVALID_BLOCK_REASON",
]

SCHEMA_VERSION: Final[str] = "action-center-view-1"
ALLOWED_MODES: Final[frozenset[str]] = frozenset({"synthetic"})
ALLOWED_CATEGORIES: Final[frozenset[str]] = frozenset(
    {"message_review", "reply_review", "dispatch_exception", "research_review"}
)
ALLOWED_STATES: Final[frozenset[str]] = frozenset({"needs_review", "blocked", "waiting"})

MAX_ITEMS_LIMIT: Final[int] = 100
MAX_SOURCES_LIMIT: Final[int] = 20
MAX_BODY_CHARS: Final[int] = 20000
MAX_SINGLE_LINE_CHARS: Final[int] = 500
MAX_REASON_CHARS: Final[int] = 4000
MAX_SOURCE_FIELD_CHARS: Final[int] = 2000

ERR_INVALID_ROOT: Final[str] = "ERR_INVALID_ROOT"
ERR_UNSUPPORTED_SCHEMA: Final[str] = "ERR_UNSUPPORTED_SCHEMA"
ERR_UNSUPPORTED_MODE: Final[str] = "ERR_UNSUPPORTED_MODE"
ERR_MISSING_KEY: Final[str] = "ERR_MISSING_KEY"
ERR_UNKNOWN_KEY: Final[str] = "ERR_UNKNOWN_KEY"
ERR_FIELD_TYPE: Final[str] = "ERR_FIELD_TYPE"
ERR_INVALID_TIMESTAMP: Final[str] = "ERR_INVALID_TIMESTAMP"
ERR_LIMIT_EXCEEDED: Final[str] = "ERR_LIMIT_EXCEEDED"
ERR_DUPLICATE_TASK_ID: Final[str] = "ERR_DUPLICATE_TASK_ID"
ERR_INVALID_UUID: Final[str] = "ERR_INVALID_UUID"
ERR_INVALID_VERSION: Final[str] = "ERR_INVALID_VERSION"
ERR_INVALID_ENUM: Final[str] = "ERR_INVALID_ENUM"
ERR_INVALID_DIGEST: Final[str] = "ERR_INVALID_DIGEST"
ERR_CONTROL_CHARS: Final[str] = "ERR_CONTROL_CHARS"
ERR_STRING_LENGTH: Final[str] = "ERR_STRING_LENGTH"
ERR_INVALID_BLOCK_REASON: Final[str] = "ERR_INVALID_BLOCK_REASON"

UUID_REGEX: Final[re.Pattern[str]] = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
DIGEST_REGEX: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
CONTROL_CHARS_EXCEPT_WHITESPACE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
STRICT_SINGLE_LINE_CONTROL_CHARS: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


class SnapshotValidationError(ValueError):
    """Raised when the snapshot contract action-center-view-1 is violated."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _check_keys(obj: dict[str, Any], expected_keys: set[str]) -> None:
    actual = set(obj.keys())
    missing = expected_keys - actual
    if missing:
        raise SnapshotValidationError(ERR_MISSING_KEY)
    unknown = actual - expected_keys
    if unknown:
        raise SnapshotValidationError(ERR_UNKNOWN_KEY)


def _validate_single_line_str(val: Any, max_len: int = MAX_SINGLE_LINE_CHARS, allow_empty: bool = False) -> None:
    if not isinstance(val, str):
        raise SnapshotValidationError(ERR_FIELD_TYPE)
    if not allow_empty and len(val.strip()) == 0:
        raise SnapshotValidationError(ERR_STRING_LENGTH)
    if len(val) > max_len:
        raise SnapshotValidationError(ERR_STRING_LENGTH)
    if STRICT_SINGLE_LINE_CONTROL_CHARS.search(val):
        raise SnapshotValidationError(ERR_CONTROL_CHARS)


def _validate_multiline_str(val: Any, max_len: int) -> None:
    if not isinstance(val, str):
        raise SnapshotValidationError(ERR_FIELD_TYPE)
    if len(val.strip()) == 0:
        raise SnapshotValidationError(ERR_STRING_LENGTH)
    if len(val) > max_len:
        raise SnapshotValidationError(ERR_STRING_LENGTH)
    if CONTROL_CHARS_EXCEPT_WHITESPACE.search(val):
        raise SnapshotValidationError(ERR_CONTROL_CHARS)


def _validate_positive_int(val: Any) -> None:
    # Explicitly reject boolean instances as bool subclasses int in Python
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise SnapshotValidationError(ERR_INVALID_VERSION)


def _validate_snapshot(snapshot: Any) -> None:
    if not isinstance(snapshot, dict):
        raise SnapshotValidationError(ERR_INVALID_ROOT)

    root_keys = {"schema_version", "generated_at", "mode", "items"}
    _check_keys(snapshot, root_keys)

    if not isinstance(snapshot["schema_version"], str) or not isinstance(snapshot["mode"], str):
        raise SnapshotValidationError(ERR_FIELD_TYPE)
    if snapshot["schema_version"] != SCHEMA_VERSION:
        raise SnapshotValidationError(ERR_UNSUPPORTED_SCHEMA)

    if snapshot["mode"] not in ALLOWED_MODES:
        raise SnapshotValidationError(ERR_UNSUPPORTED_MODE)

    gen_at = snapshot["generated_at"]
    if not isinstance(gen_at, str):
        raise SnapshotValidationError(ERR_FIELD_TYPE)
    _validate_single_line_str(gen_at)
    try:
        dt = datetime.datetime.fromisoformat(gen_at)
    except (ValueError, OverflowError):
        raise SnapshotValidationError(ERR_INVALID_TIMESTAMP) from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise SnapshotValidationError(ERR_INVALID_TIMESTAMP)

    items = snapshot["items"]
    if not isinstance(items, list):
        raise SnapshotValidationError(ERR_FIELD_TYPE)

    if len(items) > MAX_ITEMS_LIMIT:
        raise SnapshotValidationError(ERR_LIMIT_EXCEEDED)

    item_keys = {
        "task_id",
        "task_version",
        "category",
        "state",
        "company_name",
        "company_domain",
        "contact_name",
        "reason",
        "message",
        "sources",
        "block_reason",
    }
    message_keys = {"message_id", "version", "digest", "sender", "recipient", "subject", "body"}
    source_keys = {"reference", "note"}

    seen_task_ids: set[str] = set()

    for item in items:
        if not isinstance(item, dict):
            raise SnapshotValidationError(ERR_FIELD_TYPE)
        _check_keys(item, item_keys)

        task_id = item["task_id"]
        if not isinstance(task_id, str) or not UUID_REGEX.fullmatch(task_id):
            raise SnapshotValidationError(ERR_INVALID_UUID)
        task_id_lower = task_id.lower()
        if task_id_lower in seen_task_ids:
            raise SnapshotValidationError(ERR_DUPLICATE_TASK_ID)
        seen_task_ids.add(task_id_lower)

        _validate_positive_int(item["task_version"])

        if not isinstance(item["category"], str) or item["category"] not in ALLOWED_CATEGORIES:
            raise SnapshotValidationError(ERR_INVALID_ENUM)

        state = item["state"]
        if not isinstance(state, str) or state not in ALLOWED_STATES:
            raise SnapshotValidationError(ERR_INVALID_ENUM)

        for identity_field in ("company_name", "company_domain", "contact_name"):
            val = item[identity_field]
            if val is not None:
                _validate_single_line_str(val, MAX_SINGLE_LINE_CHARS)

        _validate_multiline_str(item["reason"], MAX_REASON_CHARS)

        block_reason = item["block_reason"]
        if state == "blocked":
            if block_reason is None:
                raise SnapshotValidationError(ERR_INVALID_BLOCK_REASON)
            _validate_multiline_str(block_reason, MAX_REASON_CHARS)
        else:
            if block_reason is not None:
                raise SnapshotValidationError(ERR_INVALID_BLOCK_REASON)

        msg = item["message"]
        if msg is not None:
            if not isinstance(msg, dict):
                raise SnapshotValidationError(ERR_FIELD_TYPE)
            _check_keys(msg, message_keys)

            if not isinstance(msg["message_id"], str) or not UUID_REGEX.fullmatch(msg["message_id"]):
                raise SnapshotValidationError(ERR_INVALID_UUID)

            _validate_positive_int(msg["version"])

            digest = msg["digest"]
            if not isinstance(digest, str) or not DIGEST_REGEX.fullmatch(digest):
                raise SnapshotValidationError(ERR_INVALID_DIGEST)

            _validate_single_line_str(msg["sender"], MAX_SINGLE_LINE_CHARS)
            _validate_single_line_str(msg["recipient"], MAX_SINGLE_LINE_CHARS)
            _validate_single_line_str(msg["subject"], MAX_SINGLE_LINE_CHARS, allow_empty=True)

            body = msg["body"]
            if not isinstance(body, str):
                raise SnapshotValidationError(ERR_FIELD_TYPE)
            if len(body) > MAX_BODY_CHARS:
                raise SnapshotValidationError(ERR_STRING_LENGTH)
            if CONTROL_CHARS_EXCEPT_WHITESPACE.search(body):
                raise SnapshotValidationError(ERR_CONTROL_CHARS)

        sources = item["sources"]
        if not isinstance(sources, list):
            raise SnapshotValidationError(ERR_FIELD_TYPE)
        if len(sources) > MAX_SOURCES_LIMIT:
            raise SnapshotValidationError(ERR_LIMIT_EXCEEDED)

        for src in sources:
            if not isinstance(src, dict):
                raise SnapshotValidationError(ERR_FIELD_TYPE)
            _check_keys(src, source_keys)
            _validate_single_line_str(src["reference"], MAX_SOURCE_FIELD_CHARS)
            _validate_single_line_str(src["note"], MAX_SOURCE_FIELD_CHARS)


CATEGORY_LABELS: Final[dict[str, str]] = {
    "message_review": "Wiadomość wychodząca",
    "reply_review": "Odpowiedź od kontaktu",
    "dispatch_exception": "Wyjątek wysyłki",
    "research_review": "Weryfikacja researchu",
}

STATE_CONFIG: Final[dict[str, dict[str, str]]] = {
    "needs_review": {"heading": "Do przejrzenia", "badge_class": "badge-review"},
    "blocked": {"heading": "Zablokowane", "badge_class": "badge-blocked"},
    "waiting": {"heading": "Oczekujące", "badge_class": "badge-waiting"},
}

BASE_CSS: Final[str] = """
:root {
  --ink: #171715;
  --paper: #F6F3EB;
  --card-bg: #FFFFFF;
  --blue: #2348FF;
  --pink: #FF5DA8;
  --border-subtle: #E2DDD3;
  --muted: #6B685F;
  --blocked-bg: #FFF5F7;
  --blocked-border: #FF5DA8;
  --waiting-bg: #F4F6FB;
  --review-bg: #EDF1FF;
}

*, *::before, *::after {
  box-sizing: border-box;
}

body {
  margin: 0;
  padding: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background-color: var(--paper);
  color: var(--ink);
  line-height: 1.5;
  font-size: 15px;
}

.container {
  max-width: 1320px;
  margin: 0 auto;
  padding: 24px 16px 64px 16px;
}

header.app-header {
  border-bottom: 2px solid var(--border-subtle);
  padding-bottom: 20px;
  margin-bottom: 28px;
}

.brand-row {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}

.brand-name {
  font-weight: 800;
  font-size: 20px;
  letter-spacing: -0.02em;
  color: var(--ink);
}

.synthetic-pill {
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  background-color: var(--ink);
  color: var(--paper);
  padding: 3px 8px;
  border-radius: 4px;
}

.title-row {
  margin-top: 12px;
}

h1 {
  font-size: 28px;
  font-weight: 700;
  margin: 0 0 6px 0;
  letter-spacing: -0.03em;
}

.snapshot-meta {
  font-size: 13px;
  color: var(--muted);
}

.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 16px;
  margin-bottom: 32px;
}

.stat-card {
  background-color: var(--card-bg);
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  padding: 16px;
}

.stat-label {
  font-size: 13px;
  color: var(--muted);
  font-weight: 500;
}

.stat-value {
  font-size: 32px;
  font-weight: 700;
  line-height: 1.1;
  margin-top: 4px;
}

.readonly-banner {
  background-color: #F0EDE4;
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  padding: 12px 16px;
  font-size: 13px;
  color: var(--ink);
  margin-bottom: 32px;
}

.state-group {
  margin-bottom: 40px;
}

.state-group-title {
  font-size: 20px;
  font-weight: 700;
  margin: 0 0 16px 0;
  border-bottom: 1px solid var(--border-subtle);
  padding-bottom: 8px;
  display: flex;
  align-items: center;
  gap: 10px;
}

.count-bubble {
  font-size: 13px;
  background: var(--ink);
  color: #fff;
  padding: 2px 8px;
  border-radius: 12px;
  font-weight: 600;
}

.cards-container {
  display: grid;
  grid-template-columns: 1fr;
  gap: 20px;
}

.card {
  background-color: var(--card-bg);
  border: 1px solid var(--border-subtle);
  border-radius: 10px;
  padding: 24px;
  box-shadow: 0 1px 3px rgba(0,0,0,0.03);
}

.card-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 16px;
  border-bottom: 1px solid #F0ECE4;
  padding-bottom: 12px;
}

.entity-info {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
}

.company-title {
  font-size: 18px;
  font-weight: 700;
  color: var(--ink);
}

.company-domain {
  font-size: 13px;
  color: var(--muted);
}

.contact-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--blue);
}

.unknown-marker {
  font-style: italic;
  color: var(--muted);
}

.badge {
  font-size: 12px;
  font-weight: 600;
  padding: 4px 10px;
  border-radius: 4px;
  letter-spacing: 0.02em;
}

.badge-review { background-color: var(--review-bg); color: var(--blue); border: 1px solid #C7D4FF; }
.badge-blocked { background-color: var(--blocked-bg); color: #8B174C; border: 1px solid #FFBCD9; }
.badge-waiting { background-color: var(--waiting-bg); color: var(--ink); border: 1px solid #CCD5EC; }
.badge-category { background-color: #F2EFE8; color: var(--ink); border: 1px solid #E2DED5; }

.section-label {
  font-size: 11px;
  text-transform: uppercase;
  font-weight: 700;
  letter-spacing: 0.05em;
  color: var(--muted);
  margin-bottom: 4px;
}

.reason-box {
  margin-bottom: 16px;
}

.block-box {
  background-color: var(--blocked-bg);
  border-left: 4px solid var(--blocked-border);
  padding: 12px 16px;
  border-radius: 0 4px 4px 0;
  margin-bottom: 18px;
}

.block-box .section-label {
  color: #8B174C;
}

.message-preview {
  background-color: #FAFAF7;
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  padding: 16px;
  margin-bottom: 16px;
}

.message-headers {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 4px 12px;
  font-size: 13px;
  margin-bottom: 12px;
  padding-bottom: 10px;
  border-bottom: 1px solid #EBE7DD;
}

.message-header-label {
  font-weight: 600;
  color: var(--muted);
}

.message-body {
  font-family: inherit;
  font-size: 14px;
  line-height: 1.6;
  margin: 0;
}

.sources-box {
  margin-bottom: 16px;
}

.source-item {
  font-size: 13px;
  padding: 6px 0;
  border-bottom: 1px dashed #EDE8DE;
}

.source-item:last-child {
  border-bottom: none;
}

.source-ref {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 12px;
  background-color: #EFECE3;
  padding: 2px 6px;
  border-radius: 3px;
  word-break: break-all;
}

.source-note {
  margin-top: 2px;
  color: var(--ink);
}

details.audit-box {
  border-top: 1px solid #F0ECE4;
  padding-top: 12px;
  margin-top: 12px;
  font-size: 12px;
}

details.audit-box summary {
  cursor: pointer;
  color: var(--muted);
  font-weight: 500;
}

details.audit-box summary:hover {
  color: var(--ink);
}

.audit-grid {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 12px;
  margin-top: 8px;
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
}

.audit-label {
  color: var(--muted);
}

.audit-value {
  word-break: break-all;
}

.preserve-text {
  white-space: pre-wrap;
  word-break: break-word;
}

.empty-state {
  text-align: center;
  padding: 64px 20px;
  background: var(--card-bg);
  border: 1px dashed var(--border-subtle);
  border-radius: 8px;
}

.empty-title {
  font-size: 18px;
  font-weight: 700;
  margin-bottom: 6px;
}

.empty-desc {
  font-size: 14px;
  color: var(--muted);
}

.entity-info, .card-header > *, .badges { min-width: 0; max-width: 100%; }
.company-title, .company-domain, .contact-name, .message-headers > span {
  overflow-wrap: anywhere;
}
.company-title { margin: 0; }
.badges { display: flex; flex-wrap: wrap; gap: 6px; }
.snapshot-meta { overflow-wrap: anywhere; }
details.audit-box summary:focus-visible { outline: 2px solid var(--blue); outline-offset: 4px; }
@media (max-width: 480px) {
  .card { padding: 16px; }
  .message-preview { padding: 12px; }
  .audit-grid { grid-template-columns: minmax(0, 1fr); }
}
"""


def _render_entity_header(item: dict[str, Any]) -> str:
    company = item["company_name"]
    domain = item["company_domain"]
    contact = item["contact_name"]

    parts: list[str] = []

    if company:
        parts.append(f'<h3 class="company-title">{html.escape(company)}</h3>')
    else:
        parts.append('<h3 class="company-title unknown-marker">Firma nieznana</h3>')

    if domain:
        parts.append(f'<span class="company-domain">({html.escape(domain)})</span>')

    if contact:
        parts.append(f'<span class="contact-name">&bull; {html.escape(contact)}</span>')
    else:
        parts.append('<span class="contact-name unknown-marker">&bull; Kontakt nieznany</span>')

    return "".join(parts)


def _render_card(item: dict[str, Any]) -> str:
    category = item["category"]
    category_label = CATEGORY_LABELS.get(category, category)
    state = item["state"]
    state_conf = STATE_CONFIG.get(state, {"heading": state, "badge_class": "badge-waiting"})

    buf: list[str] = ['<article class="card">']

    # Header
    buf.append('<div class="card-header">')
    buf.append(f'<div class="entity-info">{_render_entity_header(item)}</div>')
    buf.append('<div class="badges">')
    buf.append(f'<span class="badge badge-category">{html.escape(category_label)}</span> ')
    buf.append(f'<span class="badge {state_conf["badge_class"]}">{html.escape(state_conf["heading"])}</span>')
    buf.append("</div></div>")

    # Block reason
    if state == "blocked" and item.get("block_reason"):
        buf.append('<div class="block-box">')
        buf.append('<div class="section-label">Powód blokady</div>')
        buf.append(f'<div class="preserve-text">{html.escape(item["block_reason"])}</div>')
        buf.append("</div>")

    # Reason / Context
    buf.append('<div class="reason-box">')
    buf.append('<div class="section-label">Uzasadnienie zadania</div>')
    buf.append(f'<div class="preserve-text">{html.escape(item["reason"])}</div>')
    buf.append("</div>")

    # Message preview
    msg = item["message"]
    if msg is not None:
        buf.append('<div class="message-preview">')
        buf.append('<div class="section-label">Podgląd przygotowanej wiadomości</div>')
        buf.append('<div class="message-headers">')
        buf.append(f'<span class="message-header-label">Od:</span><span>{html.escape(msg["sender"])}</span>')
        buf.append(f'<span class="message-header-label">Do:</span><span>{html.escape(msg["recipient"])}</span>')
        buf.append(f'<span class="message-header-label">Temat:</span><span>{html.escape(msg["subject"])}</span>')
        buf.append("</div>")
        buf.append(f'<pre class="message-body preserve-text">{html.escape(msg["body"])}</pre>')
        buf.append("</div>")

    # Sources
    sources = item["sources"]
    if sources:
        buf.append('<div class="sources-box">')
        buf.append('<div class="section-label">Źródła i kontekst</div>')
        for src in sources:
            buf.append('<div class="source-item">')
            buf.append(f'<span class="source-ref">{html.escape(src["reference"])}</span>')
            buf.append(f'<div class="source-note preserve-text">{html.escape(src["note"])}</div>')
            buf.append("</div>")
        buf.append("</div>")

    # Audit Details Disclosure
    buf.append('<details class="audit-box"><summary>Identyfikatory i wersje audytowe</summary>')
    buf.append('<div class="audit-grid">')
    buf.append(f'<span class="audit-label">Task ID:</span><span class="audit-value">{html.escape(item["task_id"])}</span>')
    buf.append(f'<span class="audit-label">Task Version:</span><span class="audit-value">{item["task_version"]}</span>')
    if msg is not None:
        buf.append(f'<span class="audit-label">Message ID:</span><span class="audit-value">{html.escape(msg["message_id"])}</span>')
        buf.append(f'<span class="audit-label">Message Version:</span><span class="audit-value">{msg["version"]}</span>')
        buf.append(f'<span class="audit-label">Digest (SHA-256):</span><span class="audit-value">{html.escape(msg["digest"])}</span>')
    buf.append("</div></details>")

    buf.append("</article>")
    return "".join(buf)


def _render_action_center(snapshot: dict[str, Any], *, card_renderer=None, read_only=True) -> str:
    """Render an authorized action-center-view-1 snapshot into a standalone HTML document.

    Raises:
        SnapshotValidationError: If the snapshot violates contract types, constraints, or schemas.
    """
    _validate_snapshot(snapshot)
    card_renderer = card_renderer or _render_card

    items: list[dict[str, Any]] = snapshot["items"]
    counts = {"needs_review": 0, "blocked": 0, "waiting": 0}
    grouped_items: dict[str, list[dict[str, Any]]] = {
        "needs_review": [],
        "blocked": [],
        "waiting": [],
    }

    for item in items:
        st = item["state"]
        counts[st] += 1
        grouped_items[st].append(item)

    generated_at_str = html.escape(str(snapshot["generated_at"]))

    buf: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="pl">',
        "<head>",
        '<meta charset="UTF-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
        "<title>Centrum decyzji — Indavio</title>",
        f"<style>{BASE_CSS}</style>",
        "</head>",
        "<body>",
        '<div class="container">',
        '<header class="app-header">',
        '<div class="brand-row">',
        '<div class="brand-name">INDAVIO</div>',
        '<div class="synthetic-pill">Dane testowe — demo</div>',
        "</div>",
        '<div class="title-row">',
        "<h1>Centrum decyzji</h1>",
        f'<div class="snapshot-meta">Stan na: <time datetime="{generated_at_str}">{generated_at_str}</time></div>',
        "</div>",
        "</header>",
        '<div class="readonly-banner">',
        ("<strong>Podgląd do odczytu.</strong> Możesz przejrzeć wiadomości i blokady. Podejmowanie decyzji w tym widoku nie jest jeszcze dostępne."
         if read_only else "<strong>Decyzje dla danych testowych.</strong> Zatwierdzasz konkretną wersję wiadomości. Zapisanie decyzji nie uruchamia wysyłki."),
        "</div>",
        '<section class="stats-grid" aria-label="Podsumowanie statusów">',
        '<div class="stat-card">',
        '<div class="stat-label">Do przejrzenia</div>',
        f'<div class="stat-value">{counts["needs_review"]}</div>',
        "</div>",
        '<div class="stat-card">',
        '<div class="stat-label">Zablokowane</div>',
        f'<div class="stat-value">{counts["blocked"]}</div>',
        "</div>",
        '<div class="stat-card">',
        '<div class="stat-label">Oczekujące</div>',
        f'<div class="stat-value">{counts["waiting"]}</div>',
        "</div>",
        "</section>",
    ]

    if not items:
        buf.append('<div class="empty-state">')
        buf.append('<div class="empty-title">Brak zadań w centrum decyzji</div>')
        buf.append('<div class="empty-desc">W tym podglądzie nie ma pozycji do wyświetlenia.</div>')
        buf.append("</div>")
    else:
        for st_key in ("needs_review", "blocked", "waiting"):
            state_list = grouped_items[st_key]
            if not state_list:
                continue
            conf = STATE_CONFIG[st_key]
            buf.append(f'<section class="state-group" aria-labelledby="heading-{st_key}">')
            buf.append(
                f'<h2 id="heading-{st_key}" class="state-group-title">'
                f'{html.escape(conf["heading"])} '
                f'<span class="count-bubble">{len(state_list)}</span>'
                f"</h2>"
            )
            buf.append('<div class="cards-container">')
            for item in state_list:
                buf.append(card_renderer(item))
            buf.append("</div></section>")

    buf.append("</div>")
    buf.append("</body>")
    buf.append("</html>")

    return "\n".join(buf)


def render_action_center(snapshot: dict[str, Any]) -> str:
    """Public, pure read-only renderer; never creates decision controls."""
    return _render_action_center(snapshot)
