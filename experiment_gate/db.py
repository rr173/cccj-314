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

-- -------------------------------------------------------------------------
-- Trial gift campaign
--
-- A campaign designates confirmed experiment versions that make a visitor
-- eligible, flexible pickup points and per-point lifetime copy capacities.
-- Promises do not reserve a particular point; feasibility is a capacitated
-- bipartite matching problem over every currently valid promise.
-- -------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS gift_campaigns (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    key                         TEXT NOT NULL UNIQUE,
    name                        TEXT NOT NULL,
    status                      TEXT NOT NULL DEFAULT 'active'
                                CHECK (status IN ('active', 'paused', 'closed')),
    commitment_ttl_seconds      INTEGER NOT NULL CHECK (commitment_ttl_seconds > 0),
    created_at_us               INTEGER NOT NULL,
    updated_at_us               INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS gift_eligible_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id   INTEGER NOT NULL REFERENCES gift_campaigns(id) ON DELETE CASCADE,
    experiment_id INTEGER NOT NULL REFERENCES experiments(id),
    variant       TEXT NOT NULL,
    created_at_us INTEGER NOT NULL,
    UNIQUE (campaign_id, experiment_id, variant)
);

CREATE TABLE IF NOT EXISTS gift_pickup_points (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id   INTEGER NOT NULL REFERENCES gift_campaigns(id) ON DELETE CASCADE,
    key           TEXT NOT NULL,
    name          TEXT NOT NULL,
    total_copies  INTEGER NOT NULL CHECK (total_copies >= 0),
    created_at_us INTEGER NOT NULL,
    updated_at_us INTEGER NOT NULL,
    UNIQUE (campaign_id, key)
);

CREATE TABLE IF NOT EXISTS gift_registrations (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id              INTEGER NOT NULL REFERENCES gift_campaigns(id),
    visitor_id               TEXT NOT NULL,
    queue_seq                INTEGER NOT NULL,
    accepted_point_ids_json  TEXT NOT NULL,
    status                   TEXT NOT NULL DEFAULT 'waiting'
                             CHECK (status IN (
                                 'waiting', 'promised', 'redeemed',
                                 'cancelled', 'expired'
                             )),
    idempotency_key          TEXT,
    current_commitment_id    INTEGER,
    registered_at_us         INTEGER NOT NULL,
    updated_at_us            INTEGER NOT NULL,
    cancelled_at_us          INTEGER,
    expired_at_us            INTEGER,
    redeemed_at_us           INTEGER,
    UNIQUE (campaign_id, queue_seq),
    UNIQUE (idempotency_key)
);

-- At most one live registration/promise per visitor in a campaign.
CREATE UNIQUE INDEX IF NOT EXISTS idx_gift_registrations_one_active
    ON gift_registrations(campaign_id, visitor_id)
    WHERE status IN ('waiting', 'promised');

CREATE INDEX IF NOT EXISTS idx_gift_registrations_queue
    ON gift_registrations(campaign_id, status, queue_seq);
CREATE INDEX IF NOT EXISTS idx_gift_registrations_visitor
    ON gift_registrations(campaign_id, visitor_id, id);

CREATE TABLE IF NOT EXISTS gift_commitments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id      INTEGER NOT NULL REFERENCES gift_campaigns(id),
    registration_id  INTEGER NOT NULL UNIQUE REFERENCES gift_registrations(id),
    visitor_id       TEXT NOT NULL,
    token            TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'redeemed', 'cancelled', 'expired')),
    issued_at_us     INTEGER NOT NULL,
    expires_at_us    INTEGER NOT NULL,
    redeemed_at_us   INTEGER,
    cancelled_at_us  INTEGER,
    expired_at_us    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_gift_commitments_campaign_status
    ON gift_commitments(campaign_id, status, expires_at_us);
CREATE INDEX IF NOT EXISTS idx_gift_commitments_visitor
    ON gift_commitments(campaign_id, visitor_id);

CREATE TABLE IF NOT EXISTS gift_vouchers (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id        INTEGER NOT NULL REFERENCES gift_campaigns(id),
    commitment_id      INTEGER NOT NULL UNIQUE REFERENCES gift_commitments(id),
    registration_id    INTEGER NOT NULL UNIQUE REFERENCES gift_registrations(id),
    visitor_id         TEXT NOT NULL,
    code               TEXT NOT NULL UNIQUE,
    pickup_point_id    INTEGER NOT NULL REFERENCES gift_pickup_points(id),
    idempotency_key    TEXT,
    redeemed_at_us     INTEGER NOT NULL,
    UNIQUE (campaign_id, visitor_id),
    UNIQUE (campaign_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_gift_vouchers_point
    ON gift_vouchers(campaign_id, pickup_point_id);

-- -------------------------------------------------------------------------
-- Revenue settlement ledger
--
-- Exactly one immutable ledger configuration (single-row settlement_config).
-- The order system pushes full order snapshots; only the latest *valid*
-- revision per order is current, but every valid revision is retained so a
-- replay with the same revision number but different content is detectable.
-- Closing a batch settles only the differences since the previous close;
-- delivered batches are never rewritten -- later corrections surface as
-- differences in the next batch.
-- -------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS settlement_config (
    id                    INTEGER PRIMARY KEY CHECK (id = 1),
    lookback_seconds      INTEGER NOT NULL CHECK (lookback_seconds >= 0),
    created_at_us         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settlement_config_experiments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    config_id      INTEGER NOT NULL REFERENCES settlement_config(id),
    experiment_id  INTEGER NOT NULL REFERENCES experiments(id),
    created_at_us  INTEGER NOT NULL,
    UNIQUE (config_id, experiment_id)
);

-- One row per accepted (valid) order revision.  Exactly one revision per
-- order is 'current'; a newer revision demotes the previous one to
-- 'superseded'.  A close moves the current revision to 'settled'; a still
-- newer revision arrives afterwards as a fresh 'current' row.  Lower
-- revision rows stay for audit and same-number/different-content detection.
CREATE TABLE IF NOT EXISTS settlement_orders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id           TEXT NOT NULL,
    revision           INTEGER NOT NULL CHECK (revision > 0),
    visitor_id         TEXT NOT NULL,
    paid_at_us         INTEGER NOT NULL,
    paid_amount        INTEGER NOT NULL CHECK (paid_amount >= 0),
    refunded_amount    INTEGER NOT NULL CHECK (refunded_amount >= 0),
    net_amount         INTEGER NOT NULL
                       CHECK (net_amount >= 0 AND net_amount = paid_amount - refunded_amount),
    -- Snapshot of the attribution decided when this revision took effect.
    -- NULL means the order is not attributed to any experiment version.
    attributed_experiment_id  INTEGER REFERENCES experiments(id),
    attributed_variant        TEXT,
    state              TEXT NOT NULL
                       CHECK (state IN ('current', 'superseded', 'settled')),
    received_at_us     INTEGER NOT NULL,
    settled_batch_id   INTEGER REFERENCES settlement_batches(id),
    UNIQUE (order_id, revision)
);

-- At most one current effective revision per order, and the close scan is an
-- index-only read of this partial set: no settled history is traversed.
CREATE UNIQUE INDEX IF NOT EXISTS idx_settlement_orders_current
    ON settlement_orders(order_id) WHERE state = 'current';
CREATE INDEX IF NOT EXISTS idx_settlement_orders_state
    ON settlement_orders(state, received_at_us);
CREATE INDEX IF NOT EXISTS idx_settlement_orders_order
    ON settlement_orders(order_id, revision DESC);

CREATE TABLE IF NOT EXISTS settlement_batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_key       TEXT NOT NULL UNIQUE,
    seq             INTEGER NOT NULL UNIQUE,
    opened_at_us    INTEGER NOT NULL,
    closed_at_us    INTEGER NOT NULL,
    previous_watermark_us INTEGER NOT NULL,
    watermark_us    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settlement_batch_lines (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id                INTEGER NOT NULL REFERENCES settlement_batches(id),
    order_id                TEXT NOT NULL,
    -- Snapshot of the settled difference.  The *_experiment_id/variant columns
    -- are NULL on the unattributed side.  Amounts are signed: reversals are
    -- negative, postings positive.  The revision columns record which order
    -- revision each side came from so a delivered batch is self-describing.
    old_revision            INTEGER,
    old_experiment_id       INTEGER REFERENCES experiments(id),
    old_variant             TEXT,
    old_net_amount          INTEGER,
    new_revision            INTEGER NOT NULL,
    new_experiment_id       INTEGER REFERENCES experiments(id),
    new_variant             TEXT,
    new_net_amount          INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_settlement_batch_lines_batch
    ON settlement_batch_lines(batch_id);

-- -------------------------------------------------------------------------
-- Identity groups (admin-driven visitor merges)
--
-- The identity system tells this service that several stable visitor ids are
-- the same person.  A group is created lazily by the admin merge operation;
-- visitors that have never been merged simply have no group row and every
-- lookup treats them as a singleton group.  Historical rows (exposures,
-- permits, assignments, gift records, orders) always keep the *original*
-- visitor id they were written with; the group table only maps member ids to
-- their current group, whose ``primary_visitor_id`` is the surviving main id.
-- Groups are merged in place: the source group is emptied and removed, so
-- member ids always resolve to exactly one live group.
-- -------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS identity_groups (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    primary_visitor_id TEXT NOT NULL,
    created_at_us      INTEGER NOT NULL,
    updated_at_us      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS identity_members (
    -- One row per known visitor id; being a row means the id belongs to a
    -- group.  The PRIMARY KEY makes a second membership for the same id
    -- impossible.
    group_id     INTEGER NOT NULL REFERENCES identity_groups(id),
    visitor_id   TEXT NOT NULL PRIMARY KEY,
    merged_at_us INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_identity_members_group
    ON identity_members(group_id);

-- Append-only audit trail of admin merge decisions.  Group ids are stored as
-- plain integers because the source group is deleted once its members move;
-- the log must remain readable regardless.
CREATE TABLE IF NOT EXISTS identity_merge_log (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    source_visitor_id        TEXT NOT NULL,
    keep_visitor_id          TEXT NOT NULL,
    source_group_id          INTEGER NOT NULL,
    target_group_id          INTEGER NOT NULL,
    result_primary_visitor_id TEXT NOT NULL,
    merged_at_us             INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_identity_merge_log_visitors
    ON identity_merge_log(source_visitor_id, keep_visitor_id);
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
