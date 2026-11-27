"""SQLite schema and connection helpers for the experiment gate.

The whole database represents exactly one experiment round.  That is why the
``rounds`` table has a single row: every assignment, permit and exposure is
implicitly scoped to this round, so a confirmed exposure keeps blocking
conflicting experiments for the rest of the round even after its permit has
expired or its experiment has been paused.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS rounds (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    label         TEXT NOT NULL,
    started_at_us INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS experiments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id      INTEGER NOT NULL REFERENCES rounds(id),
    key           TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'paused')),
    variants_json TEXT NOT NULL,
    tags_json     TEXT NOT NULL,
    created_at_us INTEGER NOT NULL,
    updated_at_us INTEGER NOT NULL
);

-- The stable version reservation for a (visitor, experiment) pair.  It is
-- deliberately separate from permits: an expired permit releases the blocking
-- lease, but the visitor's reserved version must never change.
CREATE TABLE IF NOT EXISTS assignments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id       INTEGER NOT NULL REFERENCES rounds(id),
    experiment_id  INTEGER NOT NULL REFERENCES experiments(id),
    visitor_id     TEXT NOT NULL,
    variant        TEXT NOT NULL,
    assigned_at_us INTEGER NOT NULL,
    UNIQUE (experiment_id, visitor_id)
);

CREATE TABLE IF NOT EXISTS permits (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id       INTEGER NOT NULL REFERENCES rounds(id),
    -- Short-lived, single-use capability.  Never returned by read endpoints.
    token          TEXT NOT NULL UNIQUE,
    experiment_id  INTEGER NOT NULL REFERENCES experiments(id),
    visitor_id     TEXT NOT NULL,
    variant        TEXT NOT NULL,
    issued_at_us   INTEGER NOT NULL,
    expires_at_us  INTEGER NOT NULL,
    status         TEXT NOT NULL
                   CHECK (status IN ('active', 'consumed', 'voided', 'expired')),
    voided_reason  TEXT,
    voided_at_us   INTEGER,
    confirmed_at_us INTEGER
);

-- One confirmed exposure per visitor and experiment.  tags_json is a snapshot
-- of the experiment tags at the instant of confirmation: later admin edits do
-- not change the tags that constrain future experiments for this visitor.
CREATE TABLE IF NOT EXISTS exposures (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id       INTEGER NOT NULL REFERENCES rounds(id),
    permit_id      INTEGER NOT NULL UNIQUE REFERENCES permits(id),
    experiment_id  INTEGER NOT NULL REFERENCES experiments(id),
    visitor_id     TEXT NOT NULL,
    variant        TEXT NOT NULL,
    tags_json      TEXT NOT NULL,
    confirmed_at_us INTEGER NOT NULL,
    UNIQUE (experiment_id, visitor_id)
);

CREATE INDEX IF NOT EXISTS idx_permits_visitor_status
    ON permits(visitor_id, status);
CREATE INDEX IF NOT EXISTS idx_permits_experiment_status
    ON permits(experiment_id, status);
CREATE INDEX IF NOT EXISTS idx_permits_expires
    ON permits(status, expires_at_us);
CREATE INDEX IF NOT EXISTS idx_exposures_visitor
    ON exposures(visitor_id);
CREATE INDEX IF NOT EXISTS idx_assignments_experiment
    ON assignments(experiment_id);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """Open a connection with sane concurrency settings.

    Every request/thread gets its own connection.  ``isolation_level=None``
    disables Python's implicit transactions so the service can explicitly use
    ``BEGIN IMMEDIATE`` for write transactions.
    """

    conn = sqlite3.connect(
        db_path,
        timeout=30.0,
        isolation_level=None,
        # Each request opens its own connection, but FastAPI may run the sync
        # dependency and the sync endpoint on different worker threads.  The
        # connection never leaves that one request; cross-request safety comes
        # from SQLite's own locking, not from a shared connection.
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Serialized write transaction.

    ``BEGIN IMMEDIATE`` takes the write lock up front.  This is what makes the
    claim/confirm/pause/tag-update checks atomic: two concurrent confirmations
    for conflicting pending permits cannot both pass the check.
    """

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Consistent snapshot for multi-query reads."""

    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.rollback()


def init_db(db_path: str, started_at_us: int) -> None:
    path = Path(db_path)
    if path.parent and str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO rounds(id, label, started_at_us) VALUES (1, ?, ?)",
            ("round-1", started_at_us),
        )
    finally:
        conn.close()
