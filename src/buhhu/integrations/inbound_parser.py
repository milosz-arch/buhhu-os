"""Offline RFC 5322 extraction with bounded, iterative MIME traversal.

Reviewed/reworked from the Gemini candidate. We never invoke a recursive full
message parser: each node uses BytesHeaderParser on headers only. All children,
including attachments, reserve a depth/part slot before their headers are parsed.
No content is executed, rendered, fetched, stored, classified or authorized.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parsedate_to_datetime
import re


MAX_INPUT_BYTES = 2 * 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_PARTS_LIMIT = 200
MAX_DEPTH_LIMIT = 20
ERR_INPUT_TOO_LARGE = 'ERR_INPUT_TOO_LARGE'
ERR_HEADERS_TOO_LARGE = 'ERR_HEADERS_TOO_LARGE'
ERR_MAX_PARTS_EXCEEDED = 'ERR_MAX_PARTS_EXCEEDED'
ERR_MAX_DEPTH_EXCEEDED = 'ERR_MAX_DEPTH_EXCEEDED'
ERR_DUPLICATE_SINGLETON_HEADER = 'ERR_DUPLICATE_SINGLETON_HEADER'
ERR_MALFORMED_MIME = 'ERR_MALFORMED_MIME'
ERR_UNSUPPORTED_MIME = 'ERR_UNSUPPORTED_MIME'
WARN_MALFORMED_DATE = 'WARN_MALFORMED_DATE'
WARN_NAIVE_DATE = 'WARN_NAIVE_DATE'
WARN_HEADER_DECODE_DEFECT = 'WARN_HEADER_DECODE_DEFECT'
WARN_BODY_DECODE_DEFECT = 'WARN_BODY_DECODE_DEFECT'
WARN_MIME_DEFECT = 'WARN_MIME_DEFECT'
WARN_MALFORMED_ADDRESS = 'WARN_MALFORMED_ADDRESS'
WARN_MALFORMED_ID = 'WARN_MALFORMED_ID'

_LINES = re.compile(rb'[^\r\n]*(?:\r\n|\r|\n|$)')
_IDS = re.compile(r'<[^<>\s]+@[^<>\s]+>')
_SINGLETONS = frozenset({
    'message-id', 'date', 'from', 'sender', 'subject', 'in-reply-to',
    'references', 'auto-submitted', 'precedence', 'content-type',
    'content-transfer-encoding', 'content-disposition', 'mime-version',
})


class InboundParseError(ValueError):
    """Safe code only; no email content appears in the error message."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class Address:
    display_name: str
    address: str


@dataclass(frozen=True, slots=True)
class ParsedInboundEmail:
    message_id: str | None
    in_reply_to: tuple[str, ...]
    references: tuple[str, ...]
    from_addresses: tuple[Address, ...]
    to_addresses: tuple[Address, ...]
    cc_addresses: tuple[Address, ...]
    subject: str
    sent_at: datetime | None
    text_body: str | None
    html_body: str | None
    auto_submitted: str | None
    precedence: str | None
    warnings: tuple[str, ...]


def _lines(raw):
    for match in _LINES.finditer(raw):
        line = match.group()
        if line:
            yield line, match.start(), match.end()


def _split_entity(raw):
    for line, start, end in _lines(raw):
        if start > MAX_HEADER_BYTES:
            raise InboundParseError(ERR_HEADERS_TOO_LARGE)
        if not line.rstrip(b'\r\n'):
            return raw[:start], raw[end:], True
        if end > MAX_HEADER_BYTES:
            raise InboundParseError(ERR_HEADERS_TOO_LARGE)
    return raw, b'', False


def _header_warnings(msg, warnings):
    if msg.defects:
        warnings.append(WARN_MIME_DEFECT)
    for _, header in msg.items():
        if getattr(header, 'defects', ()):
            warnings.append(WARN_HEADER_DECODE_DEFECT)


def _headers(raw, default_type, warnings):
    if len(raw) > MAX_HEADER_BYTES:
        raise InboundParseError(ERR_HEADERS_TOO_LARGE)
    msg = BytesHeaderParser(policy=policy.default).parsebytes(raw)
    # Header-only parsing may identify malformed non-header input as payload.
    if msg.get_payload() not in ('', None):
        raise InboundParseError(ERR_MALFORMED_MIME)
    seen = set()
    for name in msg.keys():
        name = name.lower()
        if name in _SINGLETONS and name in seen:
            raise InboundParseError(ERR_DUPLICATE_SINGLETON_HEADER)
        seen.add(name)
    msg.set_default_type(default_type)
    _header_warnings(msg, warnings)
    return msg


def _trim_delimiter_newline(raw):
    # Exactly one preceding CRLF/LF/CR belongs to the MIME delimiter.
    if raw.endswith(b'\r\n'):
        return raw[:-2]
    if raw.endswith((b'\n', b'\r')):
        return raw[:-1]
    return raw


def _multipart_parts(body, boundary, warnings):
    opened = False
    start = None
    marker = b'--' + boundary
    for line, position, end in _lines(body):
        delimiter = line.rstrip(b'\r\n').rstrip(b' \t')
        if delimiter not in (marker, marker + b'--'):
            continue
        if start is not None:
            yield _trim_delimiter_newline(body[start:position])
        if delimiter == marker + b'--':
            if not opened:
                warnings.append(WARN_MIME_DEFECT)
            return
        opened = True
        start = end
    warnings.append(WARN_MIME_DEFECT)  # missing opening or closing boundary
    if opened and start is not None:
        yield body[start:]


def _status_blocks(body):
    start = 0
    for line, position, end in _lines(body):
        if not line.rstrip(b'\r\n'):
            if position > start:
                yield body[start:position]
            start = end
    if start < len(body):
        yield body[start:]


def _decode_leaf(msg, body, warnings):
    msg.set_payload(body)
    decoded = msg.get_payload(decode=True)
    # Transfer decoding can add defects; inspect after the call, too.
    _header_warnings(msg, warnings)
    cte = str(msg.get('Content-Transfer-Encoding', '')).strip().lower()
    if cte == 'quoted-printable' and re.search(rb'=(?![0-9a-fA-F]{2}|\r\n|\n|\r)', body):
        warnings.append(WARN_MIME_DEFECT)
    if cte not in ('', '7bit', '8bit', 'binary', 'base64', 'quoted-printable'):
        warnings.append(WARN_MIME_DEFECT)
    if not isinstance(decoded, bytes) or msg.get_content_maintype() != 'text':
        return None
    encoding = msg.get_content_charset() or 'utf-8'
    try:
        return decoded.decode(encoding)
    except (LookupError, UnicodeError):
        warnings.append(WARN_BODY_DECODE_DEFECT)
        return decoded.decode('utf-8', errors='replace')


def _ids(value, warnings):
    text = str(value or '').strip()
    result = tuple(_IDS.findall(text))
    if text and not result:
        warnings.append(WARN_MALFORMED_ID)
    return result


def _addresses(msg, name, warnings):
    result = []
    for header in msg.get_all(name, []):
        for address in header.addresses:
            if not address.username or not address.domain:
                warnings.append(WARN_MALFORMED_ADDRESS)
                continue
            local, _, domain = address.addr_spec.rpartition('@')
            result.append(Address(address.display_name, local + '@' + domain.lower()))
    return tuple(result)


def _parse(raw):
    warnings = []
    pending = [(raw, 1, False, 'text/plain')]
    reserved = 1
    root = None
    text_body = html_body = None

    def reserve(depth):
        nonlocal reserved
        if depth > MAX_DEPTH_LIMIT:
            raise InboundParseError(ERR_MAX_DEPTH_EXCEEDED)
        reserved += 1
        if reserved > MAX_PARTS_LIMIT:
            raise InboundParseError(ERR_MAX_PARTS_EXCEEDED)

    while pending:
        entity, depth, excluded, default_type = pending.pop()
        headers, body, has_separator = _split_entity(entity)
        msg = _headers(headers, default_type, warnings)
        if root is None:
            root = msg
        content_type = msg.get_content_type()
        excluded = excluded or msg.get_content_disposition() == 'attachment' or bool(msg.get_filename())
        cte = str(msg.get('Content-Transfer-Encoding', '')).strip().lower()
        children = []
        if msg.get_content_maintype() == 'multipart':
            if cte not in ('', '7bit', '8bit', 'binary'):
                raise InboundParseError(ERR_UNSUPPORTED_MIME)
            boundary = msg.get_boundary()
            if boundary is None:
                raise InboundParseError(ERR_MALFORMED_MIME)
            try:
                boundary = boundary.encode('ascii')
            except UnicodeError:
                raise InboundParseError(ERR_MALFORMED_MIME) from None
            if not 1 <= len(boundary) <= 70 or any(c < 32 or c > 126 for c in boundary):
                raise InboundParseError(ERR_MALFORMED_MIME)
            child_type = 'message/rfc822' if content_type == 'multipart/digest' else 'text/plain'
            for child in _multipart_parts(body, boundary, warnings):
                reserve(depth + 1)
                children.append((child, depth + 1, excluded, child_type))
        elif content_type in ('message/rfc822', 'message/global'):
            if cte not in ('', '7bit', '8bit', 'binary'):
                raise InboundParseError(ERR_UNSUPPORTED_MIME)
            if body:
                reserve(depth + 1)
                children.append((body, depth + 1, True, 'text/plain'))
        elif content_type == 'message/delivery-status':
            if cte not in ('', '7bit', '8bit', 'binary'):
                raise InboundParseError(ERR_UNSUPPORTED_MIME)
            # DSN fields are flat header blocks, never nested MIME messages.
            for block in _status_blocks(body):
                reserve(depth + 1)
                _headers(block, 'text/plain', warnings)
        elif msg.get_content_maintype() == 'message':
            raise InboundParseError(ERR_UNSUPPORTED_MIME)
        elif has_separator:
            value = _decode_leaf(msg, body, warnings)
            if not excluded:
                if content_type == 'text/plain' and text_body is None:
                    text_body = value
                elif content_type == 'text/html' and html_body is None:
                    html_body = value
        pending.extend(reversed(children))

    message_ids = _ids(root.get('Message-ID'), warnings)
    if len(message_ids) > 1:
        warnings.append(WARN_MALFORMED_ID)
    sent_at = None
    raw_date = next((v for k, v in root.raw_items() if k.lower() == 'date'), None)
    if raw_date:
        try:
            date = parsedate_to_datetime(raw_date)
            if date.tzinfo is None or date.utcoffset() is None:
                warnings.append(WARN_NAIVE_DATE)
            else:
                sent_at = date.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            warnings.append(WARN_MALFORMED_DATE)
    elif raw_date is not None:
        warnings.append(WARN_MALFORMED_DATE)
    in_reply_to = _ids(root.get('In-Reply-To'), warnings)
    references = _ids(root.get('References'), warnings)
    from_addresses = _addresses(root, 'From', warnings)
    to_addresses = _addresses(root, 'To', warnings)
    cc_addresses = _addresses(root, 'Cc', warnings)
    return ParsedInboundEmail(
        message_id=message_ids[0] if len(message_ids) == 1 else None,
        in_reply_to=in_reply_to, references=references,
        from_addresses=from_addresses, to_addresses=to_addresses, cc_addresses=cc_addresses,
        subject=str(root.get('Subject', '')),
        sent_at=sent_at, text_body=text_body, html_body=html_body,
        auto_submitted=str(root['Auto-Submitted']).strip() if root.get('Auto-Submitted') is not None else None,
        precedence=str(root['Precedence']).strip() if root.get('Precedence') is not None else None,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def parse_inbound_email(raw_message: bytes) -> ParsedInboundEmail:
    """Extract data from <=2 MiB mail; malformed/unsupported structures hold safely.

    Supports multipart, encapsulated RFC 822/global messages and flat DSNs.
    Encoded containers and other message/* forms are explicitly unsupported.
    Headers per node are limited to 64 KiB. Root depth=1; all nodes count,
    whether or not their content can become the visible body. HTML stays inert.
    Missing/malformed IDs/dates remain missing and carry warnings as applicable.
    """
    if not isinstance(raw_message, bytes):
        raise TypeError('raw_message must be bytes')
    if len(raw_message) > MAX_INPUT_BYTES:
        raise InboundParseError(ERR_INPUT_TOO_LARGE)
    try:
        return _parse(raw_message)
    except InboundParseError:
        raise
    except (ValueError, TypeError, LookupError, UnicodeError, AttributeError, IndexError, RecursionError):
        raise InboundParseError(ERR_MALFORMED_MIME) from None
