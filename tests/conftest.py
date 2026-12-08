"""Shared fixtures for the test suite.

canonical_data: the dataset used by the pipeline and workbook tests, sourced from sample_data/, which mirrors the real
Xero export structures for a fictional client.
http_client: a TestClient wired to a throwaway database schema, for the storage and web tests (the skip marker for
runs without a database is in tests/helpers.py).
"""
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.core.account_types import derive_pl_bs_from_tb
from app.ingest import mapping, parsers, xero_reports
from tests import SAMPLE_DIR, TEST_DATABASE_URL


@pytest.fixture
def canonical_data():
    tb_current, tb_comparative = xero_reports.parse_trial_balance(
        parsers.FileDataSource(SAMPLE_DIR / "trial_balance_current_xero.xlsx")
    )
    nominal_current = xero_reports.parse_account_transactions(
        parsers.FileDataSource(SAMPLE_DIR / "account_transactions_current_xero.xlsx")
    )
    aged_debtors = xero_reports.parse_aged_report(
        parsers.FileDataSource(SAMPLE_DIR / "aged_receivables_current_xero.xlsx"), "customer"
    )
    aged_creditors = xero_reports.parse_aged_report(
        parsers.FileDataSource(SAMPLE_DIR / "aged_payables_current_xero.xlsx"), "supplier"
    )
    pl_current, bs_current = derive_pl_bs_from_tb(tb_current)

    vat_source = parsers.FileDataSource(SAMPLE_DIR / "vat_return_current.csv")
    vat_mapping = mapping.suggest_mapping("vat_return", vat_source.raw_columns())
    vat_return = parsers.apply_mapping(vat_source, "vat_return", vat_mapping)

    bank_source = parsers.FileDataSource(SAMPLE_DIR / "bank_statement_current.csv")
    bank_mapping = mapping.suggest_mapping("bank_statement", bank_source.raw_columns())
    bank_statement = parsers.apply_mapping(bank_source, "bank_statement", bank_mapping)

    return {
        "tb_current": tb_current, "tb_comparative": tb_comparative,
        "nominal_current": nominal_current,
        "aged_debtors": aged_debtors, "aged_creditors": aged_creditors,
        "pl_current": pl_current, "bs_current": bs_current,
        "vat_return": vat_return, "bank_statement": bank_statement,
    }


@pytest.fixture
def http_client(monkeypatch):
    """A TestClient wired to a throwaway schema in the test database, so
    repeated/parallel test runs never collide and nothing here can ever
    touch the real app's data."""
    schema = f"test_{uuid.uuid4().hex[:12]}"
    admin_conn = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    admin_conn.execute(f'CREATE SCHEMA "{schema}"')
    admin_conn.close()

    separator = "&" if "?" in TEST_DATABASE_URL else "?"
    scoped_dsn = f"{TEST_DATABASE_URL}{separator}options=-csearch_path%3D{schema}"
    monkeypatch.setenv("DATABASE_URL", scoped_dsn)
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-not-for-production")

    from app import storage
    storage.db._conn = None  # force reconnect against the schema-scoped DSN

    from app.main import app
    with TestClient(app) as c:
        yield c

    storage.db._conn = None
    admin_conn = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    admin_conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
    admin_conn.close()
