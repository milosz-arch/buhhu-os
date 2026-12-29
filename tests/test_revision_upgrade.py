import hashlib
from importlib.resources import files
from uuid import uuid4

from psycopg.types.json import Jsonb

from buhhu.core import TaskService
from buhhu.db import connect, migrate


def test_existing_v1_database_upgrades_without_changing_results_receipts_or_history(unmigrated_database_url, owner):
    url = unmigrated_database_url
    original_id = uuid4()
    source = files("buhhu").joinpath("migrations/001_core.sql").read_text(encoding="utf-8")
    result = {"synthetic": True, "observations": ["Original v1 fixture"]}
    evidence = [{"reference": "mock://legacy", "note": "SYNTHETIC v1 evidence",
                 "captured_at": "2026-10-20T12:00:00+00:00"}]
    # Install the actual v1 schema and metadata; do not modify migration 001.
    with connect(url) as conn:
        conn.execute(source, prepare=False)
        conn.execute("""CREATE TABLE schema_migrations (
            name text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
        conn.execute("INSERT INTO schema_migrations(name, checksum) VALUES ('001_core.sql', %s)",
                     (hashlib.sha256(source.encode()).hexdigest(),))
    service = TaskService(url)
    service.seed(owner)
    with connect(url) as conn:
        conn.execute("""INSERT INTO tasks
            (id, title, description, department_id, owner_agent_id, priority, status,
             requested_by, result, evidence, approval, version)
            VALUES (%s, 'Existing v1 task', 'Preserve me', 'business-development',
                    'mock-sweep', 'normal', 'review', 'buhhu', %s, %s, 'pending', 4)""",
                     (original_id, Jsonb(result), Jsonb(evidence)))
        conn.execute("""INSERT INTO executions (task_id, agent_id, status, attempts, result, evidence)
            VALUES (%s, 'mock-sweep', 'succeeded', 1, %s, %s)""",
                     (original_id, Jsonb(result), Jsonb(evidence)))
        conn.execute("""INSERT INTO audit_events
            (task_id, actor, kind, previous_state, next_state, reason, task_version)
            VALUES (%s, 'agent:mock-sweep', 'result_submitted', 'in_progress', 'review',
                    'Original v1 submission', 4)""", (original_id,))
        before = conn.execute("SELECT * FROM tasks WHERE id=%s", (original_id,)).fetchone()
        receipt_before = conn.execute("SELECT * FROM executions WHERE task_id=%s", (original_id,)).fetchone()
    history_before = service.history(original_id)

    migrate(url)
    migrate(url)
    upgraded = service.get(original_id)
    assert all(upgraded[key] == value for key, value in before.items())
    assert upgraded["revision_of"] is None and upgraded["revision_reason"] is None
    assert service.history(original_id) == history_before
    with connect(url) as conn:
        assert conn.execute("SELECT * FROM executions WHERE task_id=%s", (original_id,)).fetchone() == receipt_before
        assert conn.execute("SELECT count(*) AS n FROM schema_migrations").fetchone()["n"] == 15
    revised = service.revise(owner, original_id, version=upgraded["version"], reason="Revise existing research")
    assert revised["revision"]["revision_of"] == original_id
    assert revised["original"]["result"] == result and revised["original"]["evidence"] == evidence
