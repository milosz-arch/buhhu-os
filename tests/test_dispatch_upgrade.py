"""Migration 004 preserves pre-existing synthetic grants, receipts and audit."""

import hashlib
from importlib.resources import files

from buhhu.bd.service import BDService
from buhhu.core import TaskService
from buhhu.db import connect, migrate
from test_bd import account, approved


def test_existing_outbox_approval_and_audit_survive_upgrade(unmigrated_database_url, owner):
    url = unmigrated_database_url
    with connect(url) as conn:
        conn.execute('''CREATE TABLE schema_migrations(name text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT clock_timestamp())''')
        for name in ('001_core.sql', '002_revision_policy.sql', '003_bd_synthetic.sql'):
            source = files('buhhu').joinpath('migrations', name).read_text(encoding='utf-8')
            conn.execute(source, prepare=False)
            conn.execute('INSERT INTO schema_migrations(name,checksum) VALUES (%s,%s)',
                         (name, hashlib.sha256(source.encode()).hexdigest()))
    tasks = TaskService(url)
    bd = BDService(url, tasks=tasks)
    bd.seed(owner)
    _, contact = account(bd, owner)
    draft = approved(bd, owner, contact)
    # Seed the actual old schema, not new send code that requires migration 004.
    with connect(url) as conn:
        conn.execute('''INSERT INTO bd_outbox(message_id,version,transport_key,payload,digest,status,attempts)
            SELECT message_id,version,'existing-transport-key',payload,digest,'failed',1
            FROM bd_message_versions WHERE message_id=%s''', (draft['message_id'],))
        before = conn.execute('SELECT * FROM bd_outbox').fetchone()
        grants = conn.execute('SELECT * FROM bd_approvals').fetchall()
        audit = conn.execute('SELECT * FROM bd_audit ORDER BY id').fetchall()
    old_task = tasks.get(draft['approval_task_id'])
    migrate(url)
    migrate(url)
    with connect(url) as conn:
        after = conn.execute('SELECT * FROM bd_outbox').fetchone()
        assert all(after[k] == v for k, v in before.items())
        assert after['dispatch_mode'] == 'legacy_simulation'
        assert conn.execute('SELECT * FROM bd_approvals').fetchall() == grants
        assert conn.execute('SELECT * FROM bd_audit ORDER BY id').fetchall() == audit
    assert tasks.get(draft['approval_task_id']) == old_task
    # Retrying a genuine legacy simulator failure retains its existing behavior.
    assert bd.send(owner, draft['message_id'], version=1, event_id='old-failure-retry')['status'] == 'simulated_sent'
