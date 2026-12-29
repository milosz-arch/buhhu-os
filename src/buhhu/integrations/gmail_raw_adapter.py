"""Bounded Gmail RAW response adapter for Indavio / Buhhu integrations.

Converts a raw Gmail API message dictionary to an internal envelope format.
Standard library only; zero side-effects.
"""

from __future__ import annotations

import base64
from typing import Any, Final

__all__ = [
    "RawAdapterError",
    "decode_gmail_raw",
    "MAX_RAW_BYTES",
    "MAX_ENCODED_CHARS",
    "MAX_ID_CHARS",
    # Stable error codes
    "ERR_RESPONSE_TYPE",
    "ERR_MISSING_FIELD",
    "ERR_ID",
    "ERR_RAW_TYPE",
    "ERR_RAW_ENCODING",
    "ERR_RAW_TOO_LARGE",
]

MAX_RAW_BYTES: Final[int] = 2 * 1024 * 1024  # 2 MiB (2,097,152 bytes)
# Padded maximum characters for 2 MiB: 4 * ((2097152 + 2) // 3) = 2,796,204 chars
MAX_ENCODED_CHARS: Final[int] = 4 * ((MAX_RAW_BYTES + 2) // 3)
MAX_ID_CHARS: Final[int] = 200

# Stable safe error codes
ERR_RESPONSE_TYPE: Final[str] = "ERR_RESPONSE_TYPE"
ERR_MISSING_FIELD: Final[str] = "ERR_MISSING_FIELD"
ERR_ID: Final[str] = "ERR_ID"
ERR_RAW_TYPE: Final[str] = "ERR_RAW_TYPE"
ERR_RAW_ENCODING: Final[str] = "ERR_RAW_ENCODING"
ERR_RAW_TOO_LARGE: Final[str] = "ERR_RAW_TOO_LARGE"

_BASE64URL_ALLOWED_CHARS: Final[frozenset[str]] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_="
)


class RawAdapterError(ValueError):
    """Raised when Gmail RAW payload or identity inputs violate the contract."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code


def _validate_id(val: Any) -> None:
    """Validate mailbox_id, provider id or threadId.

    Must be exact built-in str, non-empty, <=200 chars, all ASCII, no controls (0x00-0x1F, 0x7F),
    and no leading or trailing whitespace. Internal ordinary spaces are allowed.
    """
    if type(val) is not str:
        raise RawAdapterError(ERR_ID)
    if not (1 <= len(val) <= MAX_ID_CHARS):
        raise RawAdapterError(ERR_ID)
    if val != val.strip():
        raise RawAdapterError(ERR_ID)

    for ch in val:
        code_point = ord(ch)
        if code_point > 127:
            raise RawAdapterError(ERR_ID)
        if code_point < 0x20 or code_point == 0x7F:
            raise RawAdapterError(ERR_ID)


def decode_gmail_raw(mailbox_id: str, response: dict) -> dict:
    """Decode a Gmail API RAW message response into the internal envelope format.

    Order of validation:
      1. response type/keys
      2. required fields (id, raw)
      3. identities (mailbox_id, provider_message_id, thread_id)
      4. raw type
      5. encoded length preflight
      6. encoding (canonical base64url validation)
      7. decoded size

    Raises:
        RawAdapterError: With a fixed code matching the contract.
    """
    # 1. response type and keys
    if type(response) is not dict:
        raise RawAdapterError(ERR_RESPONSE_TYPE)
    for k in response.keys():
        if type(k) is not str:
            raise RawAdapterError(ERR_RESPONSE_TYPE)

    # 2. required fields presence
    if "id" not in response or "raw" not in response:
        raise RawAdapterError(ERR_MISSING_FIELD)

    # 3. identities
    _validate_id(mailbox_id)
    _validate_id(response["id"])

    thread_id = response.get("threadId")
    if thread_id is not None:
        _validate_id(thread_id)

    # 4. raw type
    raw_val = response["raw"]
    if type(raw_val) is not str:
        raise RawAdapterError(ERR_RAW_TYPE)

    # 5. encoded length preflight (checked BEFORE ASCII encoding or decoding)
    if len(raw_val) > MAX_ENCODED_CHARS:
        raise RawAdapterError(ERR_RAW_TOO_LARGE)

    # Fast-path for empty raw
    if len(raw_val) == 0:
        return {
            "mailbox_id": mailbox_id,
            "provider_message_id": response["id"],
            "thread_id": thread_id,
            "rfc_message_id": None,
            "raw_message": b"",
        }

    # 6. encoding: canonical base64url checks
    for ch in raw_val:
        if ch not in _BASE64URL_ALLOWED_CHARS:
            raise RawAdapterError(ERR_RAW_ENCODING)

    unpadded = raw_val.rstrip("=")
    pad_len = len(raw_val) - len(unpadded)

    # Padding inside string or length mod 4 = 1 is invalid
    if "=" in unpadded or pad_len > 2:
        raise RawAdapterError(ERR_RAW_ENCODING)

    rem = len(unpadded) % 4
    if rem == 1:
        raise RawAdapterError(ERR_RAW_ENCODING)

    expected_pad = (4 - rem) % 4
    # Must have either 0 padding or exactly the required padding
    if pad_len != 0 and pad_len != expected_pad:
        raise RawAdapterError(ERR_RAW_ENCODING)

    canonical_padded = unpadded + ("=" * expected_pad)

    try:
        decoded_bytes = base64.urlsafe_b64decode(canonical_padded.encode("ascii"))
    except Exception:
        raise RawAdapterError(ERR_RAW_ENCODING)

    # Canonical re-encoding comparison verifies:
    # - no non-zero unused pad bits
    # - exact canonical representation matching reconstructed padding
    re_encoded = base64.urlsafe_b64encode(decoded_bytes).decode("ascii")
    if re_encoded != canonical_padded:
        raise RawAdapterError(ERR_RAW_ENCODING)

    # 7. decoded byte size limit
    if len(decoded_bytes) > MAX_RAW_BYTES:
        raise RawAdapterError(ERR_RAW_TOO_LARGE)

    return {
        "mailbox_id": mailbox_id,
        "provider_message_id": response["id"],
        "thread_id": thread_id,
        "rfc_message_id": None,
        "raw_message": decoded_bytes,
    }
