"""The skip marker for tests that need a real Postgres database (the storage and web tests).

Those tests run against a throwaway schema in a real database (never the app's production one), so the whole path
(entity CRUD, file storage, template normalisation and the HTTP flows) is proven against a real engine, not a mock.
They are skipped automatically when no test database is reachable; set TEST_DATABASE_URL to point at one explicitly.
Only test modules that need the database import this, so a run without them never tries to connect.
"""
import psycopg
import pytest

from tests import TEST_DATABASE_URL


def database_available() -> bool:
    try:
        conn = psycopg.connect(TEST_DATABASE_URL, connect_timeout=3)
        conn.close()
        return True
    except Exception:
        return False


requires_database = pytest.mark.skipif(
    not database_available(),
    reason=(
        f"no reachable Postgres test database at {TEST_DATABASE_URL!r} - "
        "set TEST_DATABASE_URL, or run one locally, to run the storage and web tests"
    ),
)
