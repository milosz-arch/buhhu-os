"""Tests for bounded read-only Gmail collection orchestration."""

from dataclasses import FrozenInstanceError
import pytest

from buhhu.integrations.gmail_read_collector import (
    MAX_SINGLE_RAW_CHARS,
    MAX_TOTAL_RAW_CHARS,
    CollectedRaw,
    CollectedReadBatch,
    PipelineReadError,
    collect_gmail_read_batch,
    ERR_ARGUMENT,
    ERR_LIST_MESSAGE,
    ERR_LIST_RESPONSE,
    ERR_PAGE_CYCLE,
    ERR_PAGE_TOKEN,
    ERR_RAW_BUDGET,
    ERR_RAW_ID_MISMATCH,
    ERR_RAW_RESPONSE,
)


class FakeGmailClient:
    """Deterministic scriptable test client."""

    def __init__(self, pages: list[dict], raw_store: dict[str, dict] | None = None) -> None:
        self.pages = pages
        self.raw_store = raw_store or {}
        self.list_calls: list[dict] = []
        self.get_calls: list[str] = []
        self._page_idx = 0

    def list_messages(self, *, page_token: str | None, max_results: int) -> dict:
        self.list_calls.append({"page_token": page_token, "max_results": max_results})
        if self._page_idx < len(self.pages):
            resp = self.pages[self._page_idx]
            self._page_idx += 1
            return resp
        return {}

    def get_raw_message(self, *, message_id: str) -> dict:
        self.get_calls.append(message_id)
        if message_id in self.raw_store:
            return self.raw_store[message_id]
        return {"id": message_id, "raw": "DEFAULT_RAW"}


def test_1_single_and_multiple_pages_complete():
    raw_db = {
        "m1": {"id": "m1", "threadId": "t1", "raw": "RAW_1"},
        "m2": {"id": "m2", "threadId": "t2", "raw": "RAW_2"},
        "m3": {"id": "m3", "threadId": "t3", "raw": "RAW_3"},
    }
    pages = [
        {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "tok_page2"},
        {"messages": [{"id": "m3"}]},
    ]
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client, max_pages=3, max_messages=10)

    assert len(batch.messages) == 3
    assert batch.messages[0] == CollectedRaw(message_id="m1", thread_id="t1", raw="RAW_1")
    assert batch.messages[1] == CollectedRaw(message_id="m2", thread_id="t2", raw="RAW_2")
    assert batch.messages[2] == CollectedRaw(message_id="m3", thread_id="t3", raw="RAW_3")
    assert batch.next_page_token is None
    assert batch.pages_read == 2
    assert batch.complete is True

    assert client.list_calls == [
        {"page_token": None, "max_results": 10},
        {"page_token": "tok_page2", "max_results": 8},
    ]
    assert client.get_calls == ["m1", "m2", "m3"]


def test_2_missing_messages_field_and_empty_intermediate_page():
    raw_db = {"m1": {"id": "m1", "raw": "RAW_1"}}
    pages = [
        {"resultSizeEstimate": 0, "nextPageToken": "tok_2"},  # missing messages
        {"messages": [], "nextPageToken": "tok_3"},           # empty messages list
        {"messages": [{"id": "m1"}]},
    ]
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client, max_pages=5, max_messages=10)
    assert len(batch.messages) == 1
    assert batch.messages[0].message_id == "m1"
    assert batch.pages_read == 3
    assert batch.complete is True


def test_3_repeated_ids_across_pages_and_first_order_preservation():
    raw_db = {
        "m1": {"id": "m1", "raw": "BODY_1"},
        "m2": {"id": "m2", "raw": "BODY_2"},
    }
    pages = [
        {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m1"}], "nextPageToken": "tok_2"},
        {"messages": [{"id": "m2"}], "nextPageToken": None},
    ]
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client, max_pages=3, max_messages=10)
    assert [m.message_id for m in batch.messages] == ["m1", "m2"]
    # m1 and m2 fetched exactly once
    assert client.get_calls == ["m1", "m2"]


def test_4_raw_id_mismatch_raises_error():
    pages = [{"messages": [{"id": "msg_expected"}]}]
    raw_db = {"msg_expected": {"id": "msg_tampered", "raw": "RAW"}}
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    with pytest.raises(PipelineReadError) as exc:
        collect_gmail_read_batch(client)
    assert exc.value.code == ERR_RAW_ID_MISMATCH
    assert "msg" not in str(exc.value)


def test_5_thread_id_precedence_and_spacing_preservation():
    # Returned RAW threadId wins over list hint; internal spaces preserved
    pages = [{"messages": [{"id": "id with spaces", "threadId": "list_thread"}]}]
    raw_db = {
        "id with spaces": {
            "id": "id with spaces",
            "threadId": "raw thread wins",
            "raw": "RAW",
        }
    }
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client)
    assert batch.messages[0].message_id == "id with spaces"
    assert batch.messages[0].thread_id == "raw thread wins"


def test_6_page_token_cycles_direct_and_longer():
    # Direct cycle back to initial token
    client_direct = FakeGmailClient(
        pages=[{"messages": [], "nextPageToken": "initial_tok"}],
    )
    with pytest.raises(PipelineReadError) as exc:
        collect_gmail_read_batch(client_direct, page_token="initial_tok")
    assert exc.value.code == ERR_PAGE_CYCLE

    # Longer cycle: tok_A -> tok_B -> tok_A
    client_cycle = FakeGmailClient(
        pages=[
            {"messages": [], "nextPageToken": "tok_B"},
            {"messages": [], "nextPageToken": "tok_A"},
        ],
    )
    with pytest.raises(PipelineReadError) as exc2:
        collect_gmail_read_batch(client_cycle, page_token="tok_A")
    assert exc2.value.code == ERR_PAGE_CYCLE


def test_7_stopping_at_max_pages_without_dropping_page_entries():
    raw_db = {f"m{i}": {"id": f"m{i}", "raw": "R"} for i in range(1, 5)}
    pages = [
        {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "tok_2"},
        {"messages": [{"id": "m3"}, {"id": "m4"}], "nextPageToken": "tok_3"},
    ]
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client, max_pages=2, max_messages=10)
    assert len(batch.messages) == 4
    assert batch.pages_read == 2
    assert batch.next_page_token == "tok_3"
    assert batch.complete is False


def test_8_stopping_at_max_messages_without_truncating_processed_page():
    raw_db = {"m1": {"id": "m1", "raw": "R"}, "m2": {"id": "m2", "raw": "R"}}
    pages = [
        {"messages": [{"id": "m1"}, {"id": "m2"}], "nextPageToken": "tok_2"},
    ]
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    # max_messages is 2, whole page has 2 -> page processed completely, then stops
    batch = collect_gmail_read_batch(client, max_pages=5, max_messages=2)
    assert len(batch.messages) == 2
    assert batch.next_page_token == "tok_2"
    assert batch.complete is False


def test_9_provider_page_larger_than_requested_max_results_rejected():
    pages = [
        {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}
    ]
    client = FakeGmailClient(pages=pages)

    # Asked for max_messages=2 (max_results=2), provider returned 3
    with pytest.raises(PipelineReadError) as exc:
        collect_gmail_read_batch(client, max_messages=2)
    assert exc.value.code == ERR_LIST_RESPONSE


def test_10_argument_validation_before_calling_client():
    class ShouldNotBeCalledClient:
        def list_messages(self, **kwargs):
            raise AssertionError("Client was called!")

        def get_raw_message(self, **kwargs):
            raise AssertionError("Client was called!")

    client = ShouldNotBeCalledClient()

    # bool is not exact int
    for bad_arg in (True, False, 0, 11, -1, "3"):
        with pytest.raises(PipelineReadError) as exc:
            collect_gmail_read_batch(client, max_pages=bad_arg)  # type: ignore[arg-type]
        assert exc.value.code == ERR_ARGUMENT

    for bad_msg in (True, 0, 101, -5, "50"):
        with pytest.raises(PipelineReadError) as exc:
            collect_gmail_read_batch(client, max_messages=bad_msg)  # type: ignore[arg-type]
        assert exc.value.code == ERR_ARGUMENT

    # Malformed page token
    for bad_tok in ("", "   ", " tok", "tok ", "tok\n", "a" * 2049, "\x00"):
        with pytest.raises(PipelineReadError) as exc:
            collect_gmail_read_batch(client, page_token=bad_tok)
        assert exc.value.code == ERR_PAGE_TOKEN


def test_11_client_error_propagates_without_broad_catch():
    class ExplodingClient:
        def list_messages(self, **kwargs):
            raise ConnectionResetError("TLS disconnected")

        def get_raw_message(self, **kwargs):
            raise RuntimeError("DB error")

    client = ExplodingClient()
    with pytest.raises(ConnectionResetError):
        collect_gmail_read_batch(client)


def test_12_unknown_metadata_ignored_untraversed():
    class PoisonField:
        def __getattribute__(self, name):
            raise AssertionError("Poison attribute accessed!")

    pages = [
        {
            "messages": [{"id": "m1", "snippet": "Text", "custom": PoisonField()}],
            "unknown_page_meta": PoisonField(),
        }
    ]
    raw_db = {
        "m1": {
            "id": "m1",
            "raw": "SAFE_RAW",
            "payload": PoisonField(),
        }
    }
    client = FakeGmailClient(pages=pages, raw_store=raw_db)

    batch = collect_gmail_read_batch(client)
    assert len(batch.messages) == 1
    assert batch.messages[0].raw == "SAFE_RAW"


def test_13_exact_raw_budgets_and_limit_plus_one():
    # Exactly MAX_SINGLE_RAW_CHARS allowed
    raw_exact = "A" * MAX_SINGLE_RAW_CHARS
    client_ok = FakeGmailClient(
        pages=[{"messages": [{"id": "m1"}]}],
        raw_store={"m1": {"id": "m1", "raw": raw_exact}},
    )
    b_ok = collect_gmail_read_batch(client_ok)
    assert len(b_ok.messages[0].raw) == MAX_SINGLE_RAW_CHARS

    # Single raw limit + 1 rejected
    client_single_over = FakeGmailClient(
        pages=[{"messages": [{"id": "m1"}]}],
        raw_store={"m1": {"id": "m1", "raw": "A" * (MAX_SINGLE_RAW_CHARS + 1)}},
    )
    with pytest.raises(PipelineReadError) as exc1:
        collect_gmail_read_batch(client_single_over)
    assert exc1.value.code == ERR_RAW_BUDGET

    # Total raw budget limit + 1 across messages rejected
    chunk = "A" * MAX_SINGLE_RAW_CHARS
    client_total_over = FakeGmailClient(
        pages=[{"messages": [{"id": f"m{i}"} for i in range(1, 6)]}],
        raw_store={
            "m1": {"id": "m1", "raw": chunk},
            "m2": {"id": "m2", "raw": chunk},
            "m3": {"id": "m3", "raw": chunk},
            "m4": {"id": "m4", "raw": chunk},
            "m5": {"id": "m5", "raw": "A"},
        },
    )
    with pytest.raises(PipelineReadError) as exc2:
        collect_gmail_read_batch(client_total_over)
    assert exc2.value.code == ERR_RAW_BUDGET


def test_14_output_immutability():
    client = FakeGmailClient(
        pages=[{"messages": [{"id": "m1"}]}],
        raw_store={"m1": {"id": "m1", "raw": "RAW"}},
    )
    batch = collect_gmail_read_batch(client)

    with pytest.raises(FrozenInstanceError):
        batch.pages_read = 99  # type: ignore[misc]

    with pytest.raises(FrozenInstanceError):
        batch.messages[0].raw = "NEW"  # type: ignore[misc]
