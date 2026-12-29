from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from buhhu.adapters import AdapterOutput, MockSweep
from buhhu.core import Actor, Conflict, Forbidden, InvalidInput
from buhhu.db import connect


def submitted(service, owner, *, approval="pending", dependencies=None):
    task = service.create(owner, title="Review original research", description="Synthetic company context",
                          priority="high", due_at="2026-12-01T12:00:00Z",
                          approval_required=approval != "not_required", dependencies=dependencies)
    task = service.assign(owner, task["id"], "mock-sweep", version=task["version"], reason="Assign original")
    service.execute(owner, task["id"])
    task = service.get(task["id"])
    if approval in ("approved", "rejected"):
        task = service.approve(owner, task["id"], version=task["version"], reason="Initial review",
                               reject=approval == "rejected")
    return task


def receipt(service, task_id):
    with connect(service.database_url) as conn:
        return conn.execute("SELECT * FROM executions WHERE task_id=%s", (task_id,)).fetchone()


def assert_no_revision(service, original, history):
    assert service.get(original["id"]) == original
    assert service.history(original["id"]) == history
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM tasks WHERE revision_of=%s",
                            (original["id"],)).fetchone()["n"] == 0


@pytest.mark.parametrize("approval", ["pending", "approved", "rejected", "not_required"])
def test_linked_revision_preserves_history_and_needs_fresh_execution_and_approval(service, owner, approval):
    class RecordingSweep:
        keys = []

        def execute(self, task, *, idempotency_key):
            self.keys.append(idempotency_key)
            output = MockSweep().execute(task, idempotency_key=idempotency_key)
            return AdapterOutput(output.result | {"revision_reason": task["revision_reason"]}, output.evidence)

    adapter = RecordingSweep()
    service.adapters = {"mock_sweep": adapter}
    original = submitted(service, owner, approval=approval)
    history = service.history(original["id"])
    saved_receipt = receipt(service, original["id"])

    # Stefan's reported path must fail before it changes state or approval.
    with pytest.raises(Conflict, match="revise"):
        service.transition(owner, original["id"], "in_progress", version=original["version"], reason="Changes needed")
    assert_no_revision(service, original, history)

    requested = service.revise(owner, original["id"], version=original["version"], reason="  Correct the hiring signal  ")
    old, new = requested["original"], requested["revision"]
    assert old["status"] == "cancelled" and old["approval"] == "rejected"
    assert old["version"] == original["version"] + 1
    for field in ("result", "evidence", "title", "description", "created_at", "dependencies", "owner_agent_id"):
        assert old[field] == original[field]
    assert receipt(service, original["id"]) == saved_receipt
    assert service.history(original["id"])[:-1] == history
    event = service.history(original["id"])[-1]
    assert event["kind"] == "task_revised" and event["actor"] == "human:buhhu"
    assert event["previous_state"] == "review" and event["next_state"] == "cancelled"
    assert event["reason"] == "Correct the hiring signal"
    assert event["details"]["revision_task_id"] == str(new["id"])

    assert new["id"] != old["id"] and new["revision_of"] == old["id"]
    assert new["revision_reason"] == "Correct the hiring signal"
    assert new["status"] == "inbox" and new["approval"] == "pending" and new["version"] == 1
    assert new["owner_agent_id"] is None and new["result"] is None and new["evidence"] == []
    for field in ("title", "description", "department_id", "priority", "due_at", "dependencies", "requested_by"):
        assert new[field] == original[field]
    assert original["id"] not in new["dependencies"]
    assert receipt(service, new["id"]) is None
    child_event = service.history(new["id"])[0]
    assert child_event["details"]["revision_of"] == str(old["id"])
    assert child_event["reason"] == new["revision_reason"]

    # The predecessor's receipt can be replayed without resurrecting the task.
    old_history = service.history(old["id"])
    replay = service.execute(owner, old["id"])
    assert replay["replayed"] and replay["result"] == original["result"]
    assert replay["evidence"] == original["evidence"]
    assert service.get(old["id"]) == old and service.history(old["id"]) == old_history
    for target in ("in_progress", "review", "done"):
        with pytest.raises(Conflict):
            service.transition(owner, old["id"], target, version=old["version"], reason="Attempt resurrection")
    with pytest.raises(Conflict):
        service.approve(owner, old["id"], version=old["version"], reason="Approve stale result")

    new = service.assign(owner, new["id"], "mock-sweep", version=new["version"], reason="Assign revision")
    executed = service.execute(Actor("mock-sweep"), new["id"])
    assert not executed["replayed"]
    assert adapter.keys == [str(original["id"]), str(new["id"])]
    assert executed["result"]["revision_reason"] == "Correct the hiring signal"
    new = service.get(new["id"])
    with pytest.raises(Forbidden):
        service.transition(owner, new["id"], "done", version=new["version"], reason="Try inherited approval")
    new = service.approve(owner, new["id"], version=new["version"], reason="Reviewed fresh revision")
    new = service.transition(owner, new["id"], "done", version=new["version"], reason="Accept revision")
    assert new["status"] == "done"
    assert service.execute(owner, new["id"])["replayed"]
    assert adapter.keys == [str(original["id"]), str(new["id"])]
    assert service.get(old["id"]) == old
    assert receipt(service, old["id"]) == saved_receipt


def test_revision_copies_dependencies_without_depending_on_cancelled_predecessor(service, owner):
    prerequisite = submitted(service, owner, approval="approved")
    prerequisite = service.transition(owner, prerequisite["id"], "done", version=prerequisite["version"], reason="Ready")
    original = submitted(service, owner, dependencies=[prerequisite["id"]])
    new = service.revise(owner, original["id"], version=original["version"], reason="Revise research")["revision"]
    assert new["dependencies"] == [prerequisite["id"]]
    new = service.assign(owner, new["id"], "mock-sweep", version=new["version"], reason="Assign")
    service.execute(owner, new["id"])
    assert service.get(new["id"])["status"] == "review"


@pytest.mark.parametrize("path", [(), ("blocked",), ("blocked", "assigned"), ("waiting",)])
def test_legacy_in_progress_results_cannot_be_resubmitted_by_any_path(service, owner, path):
    original = submitted(service, owner)
    saved_receipt = receipt(service, original["id"])
    # Simulate data left by the old review -> in_progress implementation.
    with connect(service.database_url) as conn:
        conn.execute("UPDATE tasks SET status='in_progress' WHERE id=%s", (original["id"],))
    task = service.get(original["id"])
    for target in path:
        task = service.transition(owner, task["id"], target, version=task["version"], reason="Legacy state")
    if task["status"] != "in_progress":
        task = service.transition(owner, task["id"], "in_progress", version=task["version"], reason="Return to work")
    history = service.history(task["id"])
    with pytest.raises(Conflict, match="fresh successful execution"):
        service.transition(owner, task["id"], "review", version=task["version"], reason="Resubmit old result")
    with pytest.raises(Conflict):
        service.approve(owner, task["id"], version=task["version"], reason="Approve old result")
    assert service.execute(owner, task["id"])["replayed"]
    assert service.get(task["id"]) == task and service.history(task["id"]) == history
    assert receipt(service, task["id"]) == saved_receipt
    # The explicit revision command also recovers pre-policy active states;
    # the owner need not restore a stale task to review to request changes.
    revised = service.revise(owner, task["id"], version=task["version"], reason="Replace legacy result")
    assert revised["original"]["status"] == "cancelled"
    assert revised["revision"]["revision_of"] == task["id"]
    assert receipt(service, task["id"]) == saved_receipt


@pytest.mark.parametrize("actor", [Actor("mock-sweep"), Actor("buhhu"), Actor("someone-else", "human")])
def test_only_owner_can_request_revisions(service, owner, actor):
    task = submitted(service, owner)
    history = service.history(task["id"])
    with pytest.raises(Forbidden):
        service.revise(actor, task["id"], version=task["version"], reason="Not authorized")
    assert_no_revision(service, task, history)


@pytest.mark.parametrize("arguments", [
    {"version": None}, {"version": True}, {"version": 0}, {"version": 1},
    {"reason": " "}, {"reason": None}, {"reason": 42},
])
def test_invalid_or_stale_revision_request_is_atomic(service, owner, arguments):
    task = submitted(service, owner)
    history = service.history(task["id"])
    kwargs = {"version": task["version"], "reason": "Needs changes"} | arguments
    with pytest.raises((InvalidInput, Conflict)):
        service.revise(owner, task["id"], **kwargs)
    assert_no_revision(service, task, history)


@pytest.mark.parametrize("status", ["inbox", "assigned", "in_progress", "blocked", "waiting", "done", "cancelled"])
def test_revision_requires_successful_result_and_nonterminal_state(service, owner, status):
    if status in ("done", "cancelled"):
        task = submitted(service, owner, approval="approved")
        task = service.transition(owner, task["id"], status, version=task["version"], reason="Finish original")
    else:
        task = service.create(owner, title="Unsubmitted task")
        if status != "inbox":
            task = service.assign(owner, task["id"], "mock-sweep", version=task["version"], reason="Assign")
        if status in ("in_progress", "blocked", "waiting"):
            task = service.transition(owner, task["id"], "in_progress", version=task["version"], reason="Start")
        if status in ("blocked", "waiting"):
            task = service.transition(owner, task["id"], status, version=task["version"], reason="Pause")
    history = service.history(task["id"])
    with pytest.raises(Conflict):
        service.revise(owner, task["id"], version=task["version"], reason="Invalid state")
    assert_no_revision(service, task, history)


def test_concurrent_revision_requests_create_one_successor(service, owner):
    task = submitted(service, owner)
    barrier = Barrier(2)

    def request_revision():
        barrier.wait(timeout=10)
        try:
            return service.revise(owner, task["id"], version=task["version"], reason="Concurrent changes")
        except Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: request_revision(), range(2)))
    assert sum(result is not None for result in results) == 1
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM tasks WHERE revision_of=%s", (task["id"],)).fetchone()["n"] == 1
    assert sum(e["kind"] == "task_revised" for e in service.history(task["id"])) == 1
    cancelled = service.get(task["id"])
    with pytest.raises(Conflict):
        service.revise(owner, cancelled["id"], version=cancelled["version"], reason="Duplicate request")


def test_revision_failure_rolls_back_both_tasks_and_audits(service, owner):
    task = submitted(service, owner)
    history = service.history(task["id"])
    with connect(service.database_url) as conn:
        conn.execute("""CREATE FUNCTION reject_revision_audit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF NEW.kind = 'task_revised' THEN RAISE EXCEPTION 'audit unavailable'; END IF;
            RETURN NEW; END $$""")
        conn.execute("""CREATE TRIGGER reject_revision BEFORE INSERT ON audit_events
            FOR EACH ROW EXECUTE FUNCTION reject_revision_audit()""")
    with pytest.raises(psycopg.errors.RaiseException):
        service.revise(owner, task["id"], version=task["version"], reason="Atomic revision")
    assert_no_revision(service, task, history)
    with connect(service.database_url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM audit_events WHERE kind='task_created'").fetchone()["n"] == 1
        conn.execute("DROP TRIGGER reject_revision ON audit_events")
    assert service.revise(owner, task["id"], version=task["version"], reason="Retry revision")["revision"]["revision_of"] == task["id"]


def test_revision_chain_preserves_immediate_parent_links(service, owner):
    first = submitted(service, owner)
    second = service.revise(owner, first["id"], version=first["version"], reason="First changes")["revision"]
    second = service.assign(owner, second["id"], "mock-sweep", version=1, reason="Assign revision")
    service.execute(owner, second["id"])
    second = service.get(second["id"])
    third = service.revise(owner, second["id"], version=second["version"], reason="Further changes")["revision"]
    assert third["revision_of"] == second["id"] and third["revision_reason"] == "Further changes"
    assert service.get(second["id"])["revision_of"] == first["id"]
