"""Bounded read-only Gmail collection orchestration for Indavio / Buhhu.

Orchestrates paginated message listing and raw retrieval through an injected
narrow read-only client. No writes; injected client calls may perform read I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Final, Protocol

__all__ = [
    "PipelineReadError",
    "CollectedRaw",
    "CollectedReadBatch",
    "collect_gmail_read_batch",
    "GmailReadOnlyClient",
    "MAX_SINGLE_RAW_CHARS",
    "MAX_TOTAL_RAW_CHARS",
    "MAX_ID_CHARS",
    "MAX_TOKEN_CHARS",
    # Stable error codes
    "ERR_ARGUMENT",
    "ERR_LIST_RESPONSE",
    "ERR_LIST_MESSAGE",
    "ERR_PAGE_TOKEN",
    "ERR_PAGE_CYCLE",
    "ERR_RAW_RESPONSE",
    "ERR_RAW_ID_MISMATCH",
    "ERR_RAW_BUDGET",
]

MAX_SINGLE_RAW_CHARS: Final[int] = 2_796_204
MAX_TOTAL_RAW_CHARS: Final[int] = 11_184_816
MAX_ID_CHARS: Final[int] = 200
MAX_TOKEN_CHARS: Final[int] = 2048

# Fixed safe error codes
ERR_ARGUMENT: Final[str] = "ERR_ARGUMENT"
ERR_LIST_RESPONSE: Final[str] = "ERR_LIST_RESPONSE"
ERR_LIST_MESSAGE: Final[str] = "ERR_LIST_MESSAGE"
ERR_PAGE_TOKEN: Final[str] = "ERR_PAGE_TOKEN"
ERR_PAGE_CYCLE: Final[str] = "ERR_PAGE_CYCLE"
ERR_RAW_RESPONSE: Final[str] = "ERR_RAW_RESPONSE"
ERR_RAW_ID_MISMATCH: Final[str] = "ERR_RAW_ID_MISMATCH"
ERR_RAW_BUDGET: Final[str] = "ERR_RAW_BUDGET"

_PRINTABLE_ASCII_REGEX: Final[re.Pattern[str]] = re.compile(r"^[\x20-\x7e]+$")


class PipelineReadError(ValueError):
    """Raised when collector arguments, provider responses, tokens or budgets are invalid."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    def __str__(self) -> str:
        return self.code


class GmailReadOnlyClient(Protocol):
    """Protocol for injected narrow read-only Gmail client capability."""

    def list_messages(self, *, page_token: str | None, max_results: int) -> dict: ...

    def get_raw_message(self, *, message_id: str) -> dict: ...


@dataclass(frozen=True, slots=True)
class CollectedRaw:
    message_id: str
    thread_id: str | None
    raw: str


@dataclass(frozen=True, slots=True)
class CollectedReadBatch:
    messages: tuple[CollectedRaw, ...]
    next_page_token: str | None
    pages_read: int
    complete: bool


def _validate_id(val: Any, error_code: str) -> None:
    if type(val) is not str:
        raise PipelineReadError(error_code)
    if not (1 <= len(val) <= MAX_ID_CHARS):
        raise PipelineReadError(error_code)
    if val != val.strip():
        raise PipelineReadError(error_code)
    if not _PRINTABLE_ASCII_REGEX.fullmatch(val):
        raise PipelineReadError(error_code)


def _validate_page_token(token: Any) -> None:
    if type(token) is not str:
        raise PipelineReadError(ERR_PAGE_TOKEN)
    if not (1 <= len(token) <= MAX_TOKEN_CHARS):
        raise PipelineReadError(ERR_PAGE_TOKEN)
    if token != token.strip():
        raise PipelineReadError(ERR_PAGE_TOKEN)
    if not _PRINTABLE_ASCII_REGEX.fullmatch(token):
        raise PipelineReadError(ERR_PAGE_TOKEN)


def _validate_collection_arguments(page_token, max_pages, max_messages):
    if type(max_pages) is not int or not 1 <= max_pages <= 10:
        raise PipelineReadError(ERR_ARGUMENT)
    if type(max_messages) is not int or not 1 <= max_messages <= 100:
        raise PipelineReadError(ERR_ARGUMENT)
    if page_token is not None:
        _validate_page_token(page_token)


def collect_gmail_read_batch(
    client: Any,
    *,
    page_token: str | None = None,
    max_pages: int = 3,
    max_messages: int = 100,
) -> CollectedReadBatch:
    """Collect a bounded batch of raw Gmail messages across pages.

    Raises:
        PipelineReadError: On invalid arguments, provider response schema defects,
                           token cycles, ID mismatches, or raw budget violations.
    """
    # 1. Validate arguments before any client invocation
    _validate_collection_arguments(page_token, max_pages, max_messages)

    current_token: str | None = page_token
    seen_tokens: set[str] = set()
    if current_token is not None:
        seen_tokens.add(current_token)

    collected_by_id: dict[str, CollectedRaw] = {}
    collected_order: list[str] = []
    total_raw_chars = 0
    pages_read = 0

    while True:
        # Determine remaining capacity for unique messages
        remaining_capacity = max_messages - len(collected_by_id)
        if remaining_capacity <= 0:
            return CollectedReadBatch(
                messages=tuple(collected_by_id[mid] for mid in collected_order),
                next_page_token=current_token,
                pages_read=pages_read,
                complete=False,
            )

        max_results = min(remaining_capacity, 100)

        # 2. Invoke list_messages on injected client
        list_resp = client.list_messages(page_token=current_token, max_results=max_results)

        # 3. Validate list response structure
        if type(list_resp) is not dict or any(type(k) is not str for k in list_resp):
            raise PipelineReadError(ERR_LIST_RESPONSE)

        raw_messages = list_resp.get("messages", [])
        if type(raw_messages) is not list:
            raise PipelineReadError(ERR_LIST_RESPONSE)
        else:
            entries = raw_messages

        if len(entries) > max_results:
            raise PipelineReadError(ERR_LIST_RESPONSE)

        page_message_ids: list[str] = []
        for entry in entries:
            if type(entry) is not dict or any(type(k) is not str for k in entry):
                raise PipelineReadError(ERR_LIST_MESSAGE)
            if "id" not in entry:
                raise PipelineReadError(ERR_LIST_MESSAGE)

            msg_id = entry["id"]
            _validate_id(msg_id, ERR_LIST_MESSAGE)

            thread_id = entry.get("threadId")
            if thread_id is not None:
                _validate_id(thread_id, ERR_LIST_MESSAGE)

            page_message_ids.append(msg_id)

        next_token = list_resp.get("nextPageToken")
        if next_token is not None:
            _validate_page_token(next_token)
            if next_token in seen_tokens:
                raise PipelineReadError(ERR_PAGE_CYCLE)

        # 4. Fetch RAW content for entries not yet collected across the call
        for msg_id in page_message_ids:
            if msg_id in collected_by_id:
                continue

            raw_resp = client.get_raw_message(message_id=msg_id)

            if type(raw_resp) is not dict or any(type(k) is not str for k in raw_resp):
                raise PipelineReadError(ERR_RAW_RESPONSE)

            if "id" not in raw_resp or "raw" not in raw_resp:
                raise PipelineReadError(ERR_RAW_RESPONSE)

            raw_id = raw_resp["id"]
            _validate_id(raw_id, ERR_RAW_RESPONSE)
            if raw_id != msg_id:
                raise PipelineReadError(ERR_RAW_ID_MISMATCH)

            raw_body = raw_resp["raw"]
            if type(raw_body) is not str:
                raise PipelineReadError(ERR_RAW_RESPONSE)

            raw_len = len(raw_body)
            if raw_len > MAX_SINGLE_RAW_CHARS:
                raise PipelineReadError(ERR_RAW_BUDGET)

            if total_raw_chars + raw_len > MAX_TOTAL_RAW_CHARS:
                raise PipelineReadError(ERR_RAW_BUDGET)

            raw_thread_id = raw_resp.get("threadId")
            if raw_thread_id is not None:
                _validate_id(raw_thread_id, ERR_RAW_RESPONSE)

            item = CollectedRaw(
                message_id=msg_id,
                thread_id=raw_thread_id,
                raw=raw_body,
            )
            collected_by_id[msg_id] = item
            collected_order.append(msg_id)
            total_raw_chars += raw_len

        pages_read += 1

        # 5. Check pagination continuation conditions
        if next_token is None:
            return CollectedReadBatch(
                messages=tuple(collected_by_id[mid] for mid in collected_order),
                next_page_token=None,
                pages_read=pages_read,
                complete=True,
            )

        seen_tokens.add(next_token)
        current_token = next_token

        if pages_read >= max_pages or len(collected_by_id) >= max_messages:
            return CollectedReadBatch(
                messages=tuple(collected_by_id[mid] for mid in collected_order),
                next_page_token=current_token,
                pages_read=pages_read,
                complete=False,
            )
