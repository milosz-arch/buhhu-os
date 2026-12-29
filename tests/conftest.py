import os
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from buhhu.core import Actor, TaskService
from buhhu.db import migrate


def pytest_sessionstart(session):
    url = os.environ.get("BUHHU_TEST_DATABASE_URL")
    if not url or not conninfo_to_dict(url).get("dbname", "").endswith("_test"):
        raise pytest.UsageError(
            "Set BUHHU_TEST_DATABASE_URL to a dedicated PostgreSQL database ending in _test. "
            "Integration tests are required and are never silently skipped."
        )


@pytest.fixture
def unmigrated_database_url():
    base = os.environ["BUHHU_TEST_DATABASE_URL"]
    schema = "test_" + uuid4().hex
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    url = make_conninfo(base, options=f"-csearch_path={schema}")
    try:
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def database_url(unmigrated_database_url):
    migrate(unmigrated_database_url)
    return unmigrated_database_url


@pytest.fixture
def owner():
    return Actor("buhhu", "human")


@pytest.fixture
def service(database_url, owner):
    service = TaskService(database_url)
    service.seed(owner)
    return service
