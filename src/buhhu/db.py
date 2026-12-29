"""Connection and transactional, checksum-verified schema migrations."""

import hashlib
from importlib.resources import files

import psycopg
from psycopg.rows import dict_row


def connect(database_url):
    conn = psycopg.connect(database_url, row_factory=dict_row, connect_timeout=5)
    conn.execute("SET TIME ZONE 'UTC'")
    return conn


def migrate(database_url):
    with connect(database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(815703001)")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            name text PRIMARY KEY, checksum text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
        for path in sorted(files("buhhu").joinpath("migrations").iterdir(), key=lambda p: p.name):
            if path.name.endswith(".sql"):
                source = path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(source.encode()).hexdigest()
                previous = conn.execute(
                    "SELECT checksum FROM schema_migrations WHERE name = %s", (path.name,)
                ).fetchone()
                if previous:
                    if previous["checksum"] != checksum:
                        raise RuntimeError(f"Applied migration changed: {path.name}")
                    continue
                conn.execute(source, prepare=False)
                conn.execute("INSERT INTO schema_migrations(name, checksum) VALUES (%s, %s)",
                             (path.name, checksum))
