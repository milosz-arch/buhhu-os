import hashlib
from importlib.resources import files

from buhhu.core import TaskService
from buhhu.db import connect, migrate


def test_foundation_upgrade_preserves_linked_revision_and_audit(unmigrated_database_url, owner):
    url = unmigrated_database_url
    with connect(url) as conn:
        conn.execute("""CREATE TABLE schema_migrations(name text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
        for name in ("001_core.sql", "002_revision_policy.sql"):
            source = files("buhhu").joinpath("migrations", name).read_text(encoding="utf-8")
            conn.execute(source, prepare=False)
            conn.execute("INSERT INTO schema_migrations(name,checksum) VALUES (%s,%s)", (name, hashlib.sha256(source.encode()).hexdigest()))
    tasks = TaskService(url)
    tasks.seed(owner)
    original = tasks.create(owner, title="Existing foundation research")
    original = tasks.assign(owner, original["id"], "mock-sweep", version=1, reason="Existing assignment")
    tasks.execute(owner, original["id"])
    original = tasks.get(original["id"])
    revision = tasks.revise(owner, original["id"], version=original["version"], reason="Existing revision")["revision"]
    old = tasks.get(original["id"])
    history = tasks.history(old["id"])
    migrate(url)
    migrate(url)
    assert tasks.get(old["id"]) == old and tasks.history(old["id"]) == history
    assert tasks.get(revision["id"]) == revision
    with connect(url) as conn:
        assert conn.execute("SELECT count(*) AS n FROM schema_migrations").fetchone()["n"] == 15
        assert conn.execute("SELECT count(*) AS n FROM bd_companies").fetchone()["n"] == 0
