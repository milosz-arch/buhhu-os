import json
import os
import subprocess
import sys


def cli(database_url, *args, success=True):
    result = subprocess.run([sys.executable, "-m", "buhhu", *map(str, args)],
                            env=os.environ | {"DATABASE_URL": database_url, "BUHHU_OWNER_ID": "buhhu"},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == (0 if success else 2), result.stderr
    if success:
        assert not result.stderr
        return json.loads(result.stdout)
    assert not result.stdout
    return json.loads(result.stderr)


def test_acceptance_lifecycle_across_real_process_restarts(database_url):
    cli(database_url, "migrate")
    cli(database_url, "seed")
    cli(database_url, "seed")
    task = cli(database_url, "create", "--title", "Research a prospective recruitment client")
    task_id = task["id"]
    task = cli(database_url, "assign", task_id, "--version", task["version"], "--reason", "Delegate mock research")
    first = cli(database_url, "execute", task_id)
    assert not first["replayed"] and first["result"]["synthetic"]
    assert first["evidence"][0]["synthetic"] and first["evidence"][0]["captured_at"]
    task = cli(database_url, "show", task_id)
    assert task["status"] == "review" and task["approval"] == "pending"
    denied = cli(database_url, "transition", task_id, "done", "--version", task["version"],
                 "--reason", "Must fail safely", success=False)
    assert denied["error"] == "Forbidden"
    # A new process retries the original request before human review, too.
    history_before = cli(database_url, "history", task_id)
    replay = cli(database_url, "execute", task_id)
    assert replay == first | {"replayed": True}
    assert cli(database_url, "history", task_id) == history_before
    task = cli(database_url, "approve", task_id, "--version", task["version"],
               "--reason", "Owner reviewed synthetic evidence")
    task = cli(database_url, "transition", task_id, "done", "--version", task["version"], "--reason", "Complete")
    history = cli(database_url, "history", task_id)
    assert [event["kind"] for event in history] == [
        "task_created", "task_assigned", "execution_started", "result_submitted",
        "approval_granted", "status_changed"]
    assert cli(database_url, "show", task_id) == task
    assert cli(database_url, "history", task_id) == history
    assert cli(database_url, "execute", task_id) == first | {"replayed": True}
    assert cli(database_url, "show", task_id) == task
    assert cli(database_url, "history", task_id) == history
    assert task["result"] == first["result"] and task["evidence"] == first["evidence"]


def test_process_crash_rolls_back_execution_then_recovers(database_url):
    cli(database_url, "seed")
    task = cli(database_url, "create", "--title", "Crash recovery")
    task = cli(database_url, "assign", task["id"], "--version", task["version"], "--reason", "Test crash")
    history = cli(database_url, "history", task["id"])
    script = """
import os
from buhhu.core import Actor, TaskService
class Crash:
    def execute(self, task, *, idempotency_key):
        os._exit(19)
service = TaskService(os.environ['DATABASE_URL'], adapters={'mock_sweep': Crash()})
service.execute(Actor('mock-sweep'), os.environ['TEST_TASK_ID'])
"""
    crash = subprocess.run([sys.executable, "-c", script], capture_output=True, timeout=30,
                           env=os.environ | {"DATABASE_URL": database_url, "TEST_TASK_ID": task["id"]})
    assert crash.returncode == 19
    assert cli(database_url, "show", task["id"]) == task
    assert cli(database_url, "history", task["id"]) == history
    assert not cli(database_url, "execute", task["id"])["replayed"]
    assert cli(database_url, "show", task["id"])["status"] == "review"


def test_reproducible_demo(database_url):
    for _ in range(2):
        result = cli(database_url, "demo")
        assert result["task"]["status"] == "done"
        assert all(result["checks"].values())


def test_cli_invalid_input_fails_without_mutation(database_url):
    denied = cli(database_url, "create", "--title", " ", success=False)
    assert denied["error"] == "InvalidInput"
    denied = cli(database_url, "show", "invalid-uuid", success=False)
    assert denied["error"] == "InvalidInput"


def test_cli_linked_revision_is_persistent_and_cannot_reapprove_old_result(database_url):
    cli(database_url, "seed")
    task = cli(database_url, "create", "--title", "Synthetic research needing revision")
    task = cli(database_url, "assign", task["id"], "--version", task["version"], "--reason", "Assign")
    original_result = cli(database_url, "execute", task["id"])
    task = cli(database_url, "show", task["id"])
    old_history = cli(database_url, "history", task["id"])
    denied = cli(database_url, "transition", task["id"], "in_progress", "--version", task["version"],
                 "--reason", "Must create linked revision", success=False)
    assert denied["error"] == "Conflict"
    revised = cli(database_url, "revise", task["id"], "--version", task["version"], "--reason", "Correct evidence notes")
    old, new = revised["original"], revised["revision"]
    assert old["status"] == "cancelled" and new["revision_of"] == old["id"]
    assert new["revision_reason"] == "Correct evidence notes"
    assert cli(database_url, "show", old["id"]) == old
    assert cli(database_url, "show", new["id"]) == new
    assert cli(database_url, "history", old["id"])[:-1] == old_history
    assert cli(database_url, "execute", old["id"]) == original_result | {"replayed": True}
    for command in ("approve", "revise"):
        denied = cli(database_url, command, old["id"], "--version", old["version"],
                     "--reason", "Cannot reuse superseded result", success=False)
        assert denied["error"] == "Conflict"
    new = cli(database_url, "assign", new["id"], "--version", new["version"], "--reason", "Assign revision")
    fresh_result = cli(database_url, "execute", new["id"])
    assert not fresh_result["replayed"]
    new = cli(database_url, "show", new["id"])
    denied = cli(database_url, "transition", new["id"], "done", "--version", new["version"],
                 "--reason", "Needs fresh approval", success=False)
    assert denied["error"] == "Forbidden"
    new = cli(database_url, "approve", new["id"], "--version", new["version"], "--reason", "Owner reviewed revision")
    new = cli(database_url, "transition", new["id"], "done", "--version", new["version"], "--reason", "Accept revision")
    assert new["status"] == "done" and new["revision_of"] == old["id"]
    assert cli(database_url, "show", new["id"]) == new
    assert cli(database_url, "show", old["id"]) == old
    assert cli(database_url, "execute", new["id"]) == fresh_result | {"replayed": True}
    assert cli(database_url, "history", new["id"])[0]["details"]["revision_of"] == old["id"]


def test_cli_does_not_expose_database_credentials():
    result = subprocess.run([sys.executable, "-m", "buhhu", "agents"],
                            env=os.environ | {"DATABASE_URL": "postgresql://owner:private-password@127.0.0.1:1/missing"},
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 3
    assert json.loads(result.stderr)["error"] == "database"
    assert "private-password" not in result.stderr + result.stdout


def test_cli_requires_database_configuration():
    environment = dict(os.environ)
    environment.pop("DATABASE_URL", None)
    result = subprocess.run([sys.executable, "-m", "buhhu", "agents"], env=environment,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 2
    assert json.loads(result.stderr)["error"] == "configuration"
