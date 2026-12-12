from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse

import httpx

SQLITE_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    lab TEXT NOT NULL CHECK (lab IN ('A', 'B')),
    cf_handle TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    is_verified INTEGER NOT NULL DEFAULT 0,
    verify_contest_id INTEGER,
    verify_problem_index TEXT,
    verify_expires_at TEXT,
    initial_sync_done INTEGER NOT NULL DEFAULT 0,
    last_submission_id INTEGER,
    last_synced_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS problems (
    problem_key TEXT PRIMARY KEY,
    contest_id INTEGER NOT NULL,
    problem_index TEXT NOT NULL,
    name TEXT NOT NULL,
    rating INTEGER,
    tags TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_user_ratings (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    week_start TEXT NOT NULL,
    rating INTEGER NOT NULL,
    PRIMARY KEY (user_id, week_start)
);

CREATE TABLE IF NOT EXISTS solves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    problem_key TEXT NOT NULL REFERENCES problems(problem_key),
    cf_submission_id INTEGER NOT NULL,
    solved_at TEXT NOT NULL,
    week_start TEXT NOT NULL,
    points INTEGER NOT NULL,
    is_baseline INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, problem_key)
);

CREATE INDEX IF NOT EXISTS idx_solves_week_user ON solves(week_start, user_id);
CREATE INDEX IF NOT EXISTS idx_solves_solved_at ON solves(solved_at DESC);

CREATE TABLE IF NOT EXISTS help_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    problem_key TEXT NOT NULL,
    problem_url TEXT NOT NULL,
    problem_name TEXT,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'closed')),
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS help_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES help_requests(id) ON DELETE CASCADE,
    helper_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed')),
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    UNIQUE (request_id, helper_id)
);

CREATE TABLE IF NOT EXISTS help_rewards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    helper_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    asker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    problem_key TEXT NOT NULL,
    offer_id INTEGER NOT NULL REFERENCES help_offers(id) ON DELETE CASCADE,
    points INTEGER NOT NULL DEFAULT 2,
    week_start TEXT NOT NULL,
    awarded_at TEXT NOT NULL,
    UNIQUE (helper_id, asker_id, problem_key)
);

CREATE INDEX IF NOT EXISTS idx_help_rewards_week ON help_rewards(week_start, helper_id);

CREATE TABLE IF NOT EXISTS sheet_problems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_start TEXT NOT NULL,
    problem_key TEXT NOT NULL REFERENCES problems(problem_key),
    sort_order INTEGER NOT NULL DEFAULT 0,
    added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    UNIQUE (week_start, problem_key)
);
"""

PG_SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        lab TEXT NOT NULL CHECK (lab IN ('A', 'B')),
        cf_handle TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        is_verified INTEGER NOT NULL DEFAULT 0,
        verify_contest_id INTEGER,
        verify_problem_index TEXT,
        verify_expires_at TEXT,
        initial_sync_done INTEGER NOT NULL DEFAULT 0,
        last_submission_id BIGINT,
        last_synced_at TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_cf_handle_lower ON users (LOWER(cf_handle))",
    """
    CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS problems (
        problem_key TEXT PRIMARY KEY,
        contest_id INTEGER NOT NULL,
        problem_index TEXT NOT NULL,
        name TEXT NOT NULL,
        rating INTEGER,
        tags TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS weekly_user_ratings (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        week_start TEXT NOT NULL,
        rating INTEGER NOT NULL,
        PRIMARY KEY (user_id, week_start)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS solves (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        problem_key TEXT NOT NULL REFERENCES problems(problem_key),
        cf_submission_id BIGINT NOT NULL,
        solved_at TEXT NOT NULL,
        week_start TEXT NOT NULL,
        points INTEGER NOT NULL,
        is_baseline INTEGER NOT NULL DEFAULT 0,
        UNIQUE (user_id, problem_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_solves_week_user ON solves(week_start, user_id)",
    "CREATE INDEX IF NOT EXISTS idx_solves_solved_at ON solves(solved_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS help_requests (
        id SERIAL PRIMARY KEY,
        asker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        problem_key TEXT NOT NULL,
        problem_url TEXT NOT NULL,
        problem_name TEXT,
        note TEXT,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'closed')),
        created_at TEXT NOT NULL,
        resolved_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS help_offers (
        id SERIAL PRIMARY KEY,
        request_id INTEGER NOT NULL REFERENCES help_requests(id) ON DELETE CASCADE,
        helper_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        message TEXT,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'confirmed')),
        created_at TEXT NOT NULL,
        confirmed_at TEXT,
        UNIQUE (request_id, helper_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS help_rewards (
        id SERIAL PRIMARY KEY,
        helper_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        asker_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        problem_key TEXT NOT NULL,
        offer_id INTEGER NOT NULL REFERENCES help_offers(id) ON DELETE CASCADE,
        points INTEGER NOT NULL DEFAULT 2,
        week_start TEXT NOT NULL,
        awarded_at TEXT NOT NULL,
        UNIQUE (helper_id, asker_id, problem_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_help_rewards_week ON help_rewards(week_start, helper_id)",
    """
    CREATE TABLE IF NOT EXISTS sheet_problems (
        id SERIAL PRIMARY KEY,
        week_start TEXT NOT NULL,
        problem_key TEXT NOT NULL REFERENCES problems(problem_key),
        sort_order INTEGER NOT NULL DEFAULT 0,
        added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        UNIQUE (week_start, problem_key)
    )
    """,
]


def is_postgres_target(db_target: str) -> bool:
    lower = db_target.strip().lower()
    return lower.startswith("postgres://") or lower.startswith("postgresql://")


def is_neon_http_target(db_target: str) -> bool:
    if not is_postgres_target(db_target):
        return False
    host = (urlparse(db_target).hostname or "").lower()
    return "neon.tech" in host


def _translate_qmark_to_pg(sql: str) -> str:
    return sql.replace("?", "%s")


def _translate_qmark_to_dollar(sql: str) -> str:
    parts = sql.split("?")
    if len(parts) == 1:
        return sql
    out = [parts[0]]
    for idx, part in enumerate(parts[1:], start=1):
        out.append(f"${idx}{part}")
    return "".join(out)


class CompatRow:
    """Row object supporting both integer indexing and column-name dict access."""

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        self._columns = list(columns)
        self._values = list(values)
        self._by_name = dict(zip(self._columns, self._values))

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._by_name[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._by_name.get(key, default)

    def keys(self) -> list[str]:
        return list(self._columns)

    def __iter__(self) -> Iterator[Any]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


class _PgCursor:
    def __init__(self, raw_cursor: Any) -> None:
        self._cur = raw_cursor
        self._cols = [d.name for d in (raw_cursor.description or [])]

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount)

    def fetchone(self) -> CompatRow | None:
        row = self._cur.fetchone()
        if row is None:
            return None
        return CompatRow(self._cols, row)

    def fetchall(self) -> list[CompatRow]:
        rows = self._cur.fetchall()
        return [CompatRow(self._cols, r) for r in rows]


class _PgConnection:
    """Minimal sqlite3-compatible wrapper around a psycopg PostgreSQL connection."""

    def __init__(self, dsn: str) -> None:
        import psycopg

        if dsn.startswith("postgres://"):
            dsn = "postgresql://" + dsn[len("postgres://") :]
        self._conn = psycopg.connect(dsn)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _PgCursor:
        pg_sql = _translate_qmark_to_pg(sql)
        cur = self._conn.execute(pg_sql, tuple(params))
        return _PgCursor(cur)

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> None:
        pg_sql = _translate_qmark_to_pg(sql)
        with self._conn.cursor() as cur:
            cur.executemany(pg_sql, seq_of_params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


class _NeonHttpCursor:
    def __init__(self, payload: dict[str, Any]) -> None:
        fields = [str(f["name"]) for f in (payload.get("fields") or [])]
        raw_rows = payload.get("rows") or []
        self._rows: list[CompatRow] = []
        for row_dict in raw_rows:
            cols = fields or list(row_dict.keys())
            vals = [row_dict.get(c) for c in cols]
            self._rows.append(CompatRow(cols, vals))
        self._pos = 0
        self._rowcount = int(payload.get("rowCount") or 0)

    @property
    def rowcount(self) -> int:
        return self._rowcount

    def fetchone(self) -> CompatRow | None:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[CompatRow]:
        rest = self._rows[self._pos :]
        self._pos = len(self._rows)
        return rest


class _NeonHttpConnection:
    """SQLite-compatible wrapper using Neon's SQL-over-HTTPS (/sql) on port 443."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        host = urlparse(dsn).hostname
        if not host:
            raise ValueError("Invalid Neon DATABASE_URL")
        self._endpoint = f"https://{host}/sql"
        self._headers = {"Neon-Connection-String": dsn}
        self._client = httpx.Client(timeout=30.0)

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        resp = self._client.post(self._endpoint, headers=self._headers, json=body)
        if resp.status_code >= 400:
            raise RuntimeError(f"Neon HTTP SQL error {resp.status_code}: {resp.text}")
        return resp.json()

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _NeonHttpCursor:
        dollar_sql = _translate_qmark_to_dollar(sql)
        payload = self._post({"query": dollar_sql, "params": list(params)})
        return _NeonHttpCursor(payload)

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> None:
        if not seq_of_params:
            return
        dollar_sql = _translate_qmark_to_dollar(sql)
        chunk_size = 500
        for start in range(0, len(seq_of_params), chunk_size):
            chunk = seq_of_params[start : start + chunk_size]
            queries = [{"query": dollar_sql, "params": list(p)} for p in chunk]
            self._post({"queries": queries})

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        self._client.close()


def get_connection(db_target: str) -> Any:
    if is_neon_http_target(db_target):
        return _NeonHttpConnection(db_target)
    if is_postgres_target(db_target):
        return _PgConnection(db_target)
    conn = sqlite3.connect(db_target, check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def init_db(db_target: str) -> None:
    conn = get_connection(db_target)
    try:
        if is_postgres_target(db_target):
            for stmt in PG_SCHEMA_STATEMENTS:
                conn.execute(stmt)
        else:
            conn.executescript(SQLITE_SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def db_session(db_target: str) -> Iterator[Any]:
    conn = get_connection(db_target)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
