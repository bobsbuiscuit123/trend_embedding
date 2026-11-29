"""PostgreSQL connection support for the cloud worker and local dashboard."""
import os
import re
import time
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime

import certifi
import psycopg
from dotenv import dotenv_values
from psycopg.conninfo import conninfo_to_dict

WORKER_LOCK = 817063201
WRITE_LOCK = 817063202
NAMED_PARAMETER = re.compile(r"(?<!:):([a-zA-Z_]\w*)")


class DatabaseUnavailable(Exception):
    """A connection failure whose message is safe to show or log."""


def dashboard_url(root):
    return os.environ.get("TREND_DASHBOARD_DATABASE_URL") or dotenv_values(root / ".env").get("TREND_DASHBOARD_DATABASE_URL")


class Row:
    def __init__(self, index, values):
        self.index = index
        self.values = tuple(
            value.astimezone(UTC).isoformat(timespec="microseconds") if isinstance(value, datetime) else value
            for value in values
        )

    def __getitem__(self, key):
        return self.values[self.index[key] if isinstance(key, str) else key]

    def __iter__(self):
        return iter(self.values)

    def keys(self):
        return self.index.keys()


def make_rows(cursor):
    index = {column.name: offset for offset, column in enumerate(cursor.description or ())}
    return lambda values: Row(index, values)


class Postgres:
    """Expose the small cursor and transaction surface shared with SQLite."""

    def __init__(self, connection):
        self.connection = connection
        self.transactions = []

    def __enter__(self):
        transaction = self.connection.transaction()
        transaction.__enter__()
        self.transactions.append(transaction)
        return self

    def __exit__(self, *args):
        return self.transactions.pop().__exit__(*args)

    def execute(self, sql, params=()):
        if sql == "BEGIN IMMEDIATE":
            return self.connection.execute("SELECT pg_advisory_xact_lock(%s)", (WRITE_LOCK,))
        if isinstance(params, Mapping):
            sql = NAMED_PARAMETER.sub(r"%(\1)s", sql)
        elif params:
            sql = sql.replace("?", "%s")
        return self.connection.execute(sql, params or None)

    def executemany(self, sql, params):
        cursor = self.connection.cursor()
        cursor.executemany(sql.replace("?", "%s"), params)
        return cursor


def is_postgres(db):
    return isinstance(db, Postgres)


@contextmanager
def open_postgres(url, *, local_test=False):
    if not url:
        raise DatabaseUnavailable("A TrendRadar PostgreSQL connection is not configured.")
    try:
        connection_options = conninfo_to_dict(url)
    except (TypeError, psycopg.Error):
        raise DatabaseUnavailable("The PostgreSQL connection setting is invalid.") from None
    hostname = connection_options.get("host", "")
    if local_test and hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise DatabaseUnavailable("Integration tests require loopback PostgreSQL.")
    policy = {"sslmode": "disable"} if local_test else {
        "sslmode": "verify-full", "sslrootcert": os.environ.get("TREND_PG_SSLROOTCERT") or certifi.where(),
    }
    for attempt in range(3):
        try:
            connection = psycopg.connect(url, **policy, connect_timeout=8, autocommit=True, row_factory=make_rows,
                                         prepare_threshold=None)
            break
        except (TypeError, psycopg.Error):
            if attempt == 2:
                raise DatabaseUnavailable("Could not connect securely to PostgreSQL. Check the host, role, password, and CA.") from None
            time.sleep(2 ** attempt)
    try:
        connection.execute("SET search_path TO trendradar, pg_catalog")
        connection.execute("SET TIME ZONE 'UTC'")
        connection.execute("SET statement_timeout TO '30s'")
        connection.execute("SET lock_timeout TO '8s'")
        yield Postgres(connection)
    except psycopg.Error as exc:
        raise DatabaseUnavailable(f"PostgreSQL operation failed (SQLSTATE {exc.sqlstate or 'unavailable'}).") from None
    finally:
        connection.close()


@contextmanager
def cloud_lock(db):
    acquired = db.execute("SELECT pg_try_advisory_lock(?)", (WORKER_LOCK,)).fetchone()[0]
    if not acquired:
        yield False
        return
    try:
        yield True
    finally:
        db.execute("SELECT pg_advisory_unlock(?)", (WORKER_LOCK,))
