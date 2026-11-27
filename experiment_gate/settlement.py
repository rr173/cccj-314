"""Revenue settlement domain logic.

One immutable ledger configuration designates the participating experiments
and the pre-payment look-back window.  Order snapshots arrive as full
revisions; exactly one revision per order is ``current`` -- a newer revision
demotes the previous one to ``superseded``, and a close moves the current
revision to ``settled``.  Attribution is decided only when an order is first
seen or when a newer revision changes the visitor or payment time:

* only *confirmed exposures* of the configured visitor/experiments count --
  reserved assignments and unconfirmed permits are not exposures;
* the exposure must be confirmed inside the inclusive look-back window before
  payment; the most recently confirmed one wins, ties broken by the smallest
  experiment key (lexicographic);
* money-only revisions keep the existing attribution, including "none";
* exposures confirmed after an order exists never rewrite it.

A close serialises through ``BEGIN IMMEDIATE`` like every other mutation, so
an order revision lands completely before or completely after a close: the
partial unique index ``idx_settlement_orders_current`` (rows whose state is
``current``) is both the "current revision" lookup and, together with the
state/received index, the exact set a close must scan -- no settled history
and no unrelated order is touched.  Settled batches are immutable; refunds
and corrections delivered later become signed differences in the next batch
rather than rewriting a delivered result.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import read_transaction, write_transaction
from .errors import Conflict, NotFound

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def iso_us(microseconds: int | None) -> str | None:
    if microseconds is None:
        return None
    return (
        (_EPOCH + timedelta(microseconds=microseconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def datetime_to_us(moment: datetime) -> int:
    """Convert a timezone-aware datetime to integer microseconds since the epoch."""

    return round((moment.astimezone(timezone.utc) - _EPOCH).total_seconds() * 1_000_000)


# ---------------------------------------------------------------------------
# Configuration (enable once, never modify)
# ---------------------------------------------------------------------------


def _config_row(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM settlement_config WHERE id = 1").fetchone()


def enable_config(
    conn: sqlite3.Connection,
    *,
    experiment_keys: list[str],
    lookback_seconds: int,
    now_us: int,
) -> dict[str, Any]:
    with write_transaction(conn):
        if _config_row(conn) is not None:
            raise Conflict(
                "the settlement ledger is already configured and cannot be modified",
                code="settlement_already_configured",
            )

        experiment_ids: list[int] = []
        for key in experiment_keys:
            row = conn.execute(
                "SELECT id FROM experiments WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                raise NotFound(
                    f"experiment {key!r} does not exist and cannot be added to the ledger",
                    details={"experiment_key": key},
                )
            experiment_ids.append(row["id"])

        conn.execute(
            "INSERT INTO settlement_config (id, lookback_seconds, created_at_us)"
            " VALUES (1, ?, ?)",
            (lookback_seconds, now_us),
        )
        conn.executemany(
            "INSERT INTO settlement_config_experiments"
            " (config_id, experiment_id, created_at_us) VALUES (1, ?, ?)",
            [(experiment_id, now_us) for experiment_id in experiment_ids],
        )
        return _config_payload(conn)


def get_config(conn: sqlite3.Connection) -> dict[str, Any]:
    with read_transaction(conn):
        if _config_row(conn) is None:
            raise NotFound("the settlement ledger has not been enabled")
        return _config_payload(conn)


def _config_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    config = _config_row(conn)
    rows = conn.execute(
        "SELECT e.key FROM settlement_config_experiments c"
        " JOIN experiments e ON e.id = c.experiment_id"
        " WHERE c.config_id = 1 ORDER BY e.key"
    ).fetchall()
    return {
        "lookback_seconds": config["lookback_seconds"],
        "experiment_keys": [row["key"] for row in rows],
        "enabled_at": iso_us(config["created_at_us"]),
        "enabled_at_us": config["created_at_us"],
    }


def _require_config(conn: sqlite3.Connection) -> sqlite3.Row:
    config = _config_row(conn)
    if config is None:
        raise Conflict(
            "the settlement ledger must be enabled before orders can be accepted",
            code="settlement_not_configured",
        )
    return config


# ---------------------------------------------------------------------------
# Attribution
# ---------------------------------------------------------------------------


def _attribute(
    conn: sqlite3.Connection,
    *,
    config_id: int,
    visitor_id: str,
    paid_at_us: int,
    lookback_seconds: int,
) -> tuple[int | None, str | None]:
    """Pick the winning confirmed exposure, if one qualifies.

    Qualifying rows are confirmed exposures of this visitor for a configured
    experiment whose confirmation time lies inside the inclusive window
    ``[paid_at - lookback, paid_at]``.  The query is visitor-scoped and uses
    the exposure indexes; nothing about other visitors is inspected.  A
    paused experiment still qualifies: pausing never erases an exposure.
    """

    window_start = paid_at_us - lookback_seconds * 1_000_000
    row = conn.execute(
        "SELECT e.experiment_id, e.variant"
        " FROM exposures e"
        " JOIN settlement_config_experiments c"
        "   ON c.experiment_id = e.experiment_id AND c.config_id = ?"
        " WHERE e.visitor_id = ?"
        "   AND e.confirmed_at_us BETWEEN ? AND ?"
        " ORDER BY e.confirmed_at_us DESC,"
        "          (SELECT key FROM experiments x WHERE x.id = e.experiment_id) ASC"
        " LIMIT 1",
        (config_id, visitor_id, window_start, paid_at_us),
    ).fetchone()
    if row is None:
        return None, None
    return row["experiment_id"], row["variant"]


# ---------------------------------------------------------------------------
# Order snapshots
# ---------------------------------------------------------------------------


def _attribution_payload(
    conn: sqlite3.Connection, experiment_id: int | None, variant: str | None
) -> dict[str, Any] | None:
    if experiment_id is None:
        return None
    experiment = conn.execute(
        "SELECT key, name FROM experiments WHERE id = ?", (experiment_id,)
    ).fetchone()
    return {
        "experiment_key": experiment["key"],
        "experiment_name": experiment["name"],
        "version": variant,
    }


def _current_row(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM settlement_orders"
        " WHERE order_id = ? AND state = 'current'",
        (order_id,),
    ).fetchone()


def submit_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    revision: int,
    visitor_id: str,
    paid_at_us: int,
    paid_amount: int,
    refunded_amount: int,
    now_us: int,
) -> dict[str, Any]:
    net_amount = paid_amount - refunded_amount

    with write_transaction(conn):
        config = _require_config(conn)

        # The highest revision number seen so far decides whether a snapshot
        # is stale, regardless of which state that row is currently in.  A
        # stale revision therefore can never resurrect itself as current
        # after the revision above it has already been settled.
        latest = conn.execute(
            "SELECT * FROM settlement_orders WHERE order_id = ?"
            " ORDER BY revision DESC LIMIT 1",
            (order_id,),
        ).fetchone()

        if latest is not None and revision < latest["revision"]:
            # Revisions may skip numbers; an older revision never changes
            # state.  Return the current effective revision of the order.
            current = _current_row(conn, order_id) or latest
            return _order_payload(
                conn,
                current,
                status="ignored_stale",
                change="none",
                now_us=now_us,
            )

        same_revision = conn.execute(
            "SELECT * FROM settlement_orders WHERE order_id = ? AND revision = ?",
            (order_id, revision),
        ).fetchone()
        if same_revision is not None:
            if (
                same_revision["visitor_id"] == visitor_id
                and same_revision["paid_at_us"] == paid_at_us
                and same_revision["paid_amount"] == paid_amount
                and same_revision["refunded_amount"] == refunded_amount
            ):
                # Identical replay of an accepted revision: no state change.
                return _order_payload(
                    conn,
                    same_revision,
                    status="unchanged",
                    change="none",
                    now_us=now_us,
                )
            raise Conflict(
                f"order {order_id!r} revision {revision} was already submitted"
                " with different content",
                code="revision_conflict",
                details={"order_id": order_id, "revision": revision},
            )

        current = _current_row(conn, order_id)
        if current is not None:
            # ``revision`` is strictly greater here: equal content was handled
            # above and a smaller number is stale.
            identity_changed = (
                current["visitor_id"] != visitor_id
                or current["paid_at_us"] != paid_at_us
            )
            if identity_changed:
                experiment_id, variant = _attribute(
                    conn,
                    config_id=config["id"],
                    visitor_id=visitor_id,
                    paid_at_us=paid_at_us,
                    lookback_seconds=config["lookback_seconds"],
                )
                change = "attribution_and_amount"
            else:
                # A money-only revision inherits the prior attribution,
                # including the unattributed case.
                experiment_id = current["attributed_experiment_id"]
                variant = current["attributed_variant"]
                change = "amount"
            conn.execute(
                "UPDATE settlement_orders SET state = 'superseded' WHERE id = ?",
                (current["id"],),
            )
        else:
            # First sighting, or a new revision after the previous one was
            # settled: attribution is evaluated from the exposures confirmed
            # before this payment.
            experiment_id, variant = _attribute(
                conn,
                config_id=config["id"],
                visitor_id=visitor_id,
                paid_at_us=paid_at_us,
                lookback_seconds=config["lookback_seconds"],
            )
            change = "created"

        cur = conn.execute(
            "INSERT INTO settlement_orders"
            " (order_id, revision, visitor_id, paid_at_us, paid_amount,"
            "  refunded_amount, net_amount, attributed_experiment_id,"
            "  attributed_variant, state, received_at_us, settled_batch_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'current', ?, NULL)",
            (
                order_id,
                revision,
                visitor_id,
                paid_at_us,
                paid_amount,
                refunded_amount,
                net_amount,
                experiment_id,
                variant,
                now_us,
            ),
        )
        inserted = conn.execute(
            "SELECT * FROM settlement_orders WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return _order_payload(
            conn, inserted, status="accepted", change=change, now_us=now_us
        )


def get_order(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    with read_transaction(conn):
        # Even a fully settled order keeps its latest valid revision, which
        # callers must still be able to query.
        row = _current_row(conn, order_id)
        if row is None:
            row = conn.execute(
                "SELECT * FROM settlement_orders WHERE order_id = ?"
                " ORDER BY revision DESC LIMIT 1",
                (order_id,),
            ).fetchone()
        if row is None:
            raise NotFound(f"order {order_id!r} has no accepted revision")
        return _order_payload(conn, row, status=None, change=None, now_us=None)


def _order_payload(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    status: str | None,
    change: str | None,
    now_us: int | None,
) -> dict[str, Any]:
    batch_key: str | None = None
    if row["settled_batch_id"] is not None:
        batch = conn.execute(
            "SELECT batch_key FROM settlement_batches WHERE id = ?",
            (row["settled_batch_id"],),
        ).fetchone()
        batch_key = batch["batch_key"] if batch is not None else None

    payload: dict[str, Any] = {
        "order_id": row["order_id"],
        "revision": row["revision"],
        "visitor_id": row["visitor_id"],
        "paid_at": iso_us(row["paid_at_us"]),
        "paid_at_us": row["paid_at_us"],
        "paid_amount": row["paid_amount"],
        "refunded_amount": row["refunded_amount"],
        "net_amount": row["net_amount"],
        "attribution": _attribution_payload(
            conn, row["attributed_experiment_id"], row["attributed_variant"]
        ),
        "state": row["state"],
        "settled": row["state"] == "settled",
        "settled_batch_id": batch_key,
    }
    if status is not None:
        payload["status"] = status
    if change is not None:
        payload["change"] = change
    if now_us is not None:
        payload["server_time_us"] = now_us
    return payload


# ---------------------------------------------------------------------------
# Close / query batches
# ---------------------------------------------------------------------------


def get_batch(conn: sqlite3.Connection, batch_key: str) -> dict[str, Any]:
    with read_transaction(conn):
        batch = conn.execute(
            "SELECT * FROM settlement_batches WHERE batch_key = ?", (batch_key,)
        ).fetchone()
        if batch is None:
            raise NotFound(f"settlement batch {batch_key!r} does not exist")
        return _batch_payload(conn, batch)


def list_batches(conn: sqlite3.Connection) -> dict[str, Any]:
    with read_transaction(conn):
        rows = conn.execute(
            "SELECT * FROM settlement_batches ORDER BY seq"
        ).fetchall()
        return {"batches": [_batch_summary(row) for row in rows]}


def close_batch(conn: sqlite3.Connection, *, batch_key: str, now_us: int) -> dict[str, Any]:
    with write_transaction(conn):
        # A retry of the same batch id must always return the original result.
        existing = conn.execute(
            "SELECT * FROM settlement_batches WHERE batch_key = ?", (batch_key,)
        ).fetchone()
        if existing is not None:
            return _batch_payload(conn, existing)

        _require_config(conn)

        previous = conn.execute(
            "SELECT * FROM settlement_batches ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        previous_watermark = previous["watermark_us"] if previous is not None else 0
        next_seq = (previous["seq"] + 1) if previous is not None else 1

        cur = conn.execute(
            "INSERT INTO settlement_batches"
            " (batch_key, seq, opened_at_us, closed_at_us,"
            "  previous_watermark_us, watermark_us)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (batch_key, next_seq, previous_watermark, now_us,
             previous_watermark, now_us),
        )
        batch_id = cur.lastrowid

        # The batch covers every revision that took effect since the previous
        # close.  The current rows are exactly that set: the previous close
        # settled the earlier ones and newer revisions demote, never delete,
        # their predecessors.  The partial/state indexes make this an
        # index-only scan of the due rows -- settled history, other orders
        # and other visitors' data are never traversed.
        due_rows = conn.execute(
            "SELECT * FROM settlement_orders"
            " WHERE state = 'current' AND received_at_us <= ?"
            " ORDER BY order_id",
            (now_us,),
        ).fetchall()

        lines: list[dict[str, Any]] = []
        totals: dict[tuple[str, str], int] = {}

        for row in due_rows:
            # The revision settled last time for this order, if any: the
            # comparison baseline for the signed difference.
            old = conn.execute(
                "SELECT * FROM settlement_orders"
                " WHERE order_id = ? AND state = 'settled'"
                " ORDER BY revision DESC LIMIT 1",
                (row["order_id"],),
            ).fetchone()
            line = _build_line(conn, row, old)
            conn.execute(
                "INSERT INTO settlement_batch_lines"
                " (batch_id, order_id, old_revision, old_experiment_id, old_variant,"
                "  old_net_amount, new_revision, new_experiment_id, new_variant,"
                "  new_net_amount)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    row["order_id"],
                    line["old_revision"],
                    line["old_experiment_id"],
                    line["old_variant"],
                    line["old_net_amount"],
                    line["new_revision"],
                    line["new_experiment_id"],
                    line["new_variant"],
                    line["new_net_amount"],
                ),
            )
            conn.execute(
                "UPDATE settlement_orders SET state = 'settled',"
                " settled_batch_id = ? WHERE id = ?",
                (batch_id, row["id"]),
            )

            if line["entries"]:
                lines.append(
                    {
                        "order_id": row["order_id"],
                        "old": line["old_payload"],
                        "new": line["new_payload"],
                        "entries": line["entries"],
                    }
                )
                for entry in line["entries"]:
                    key = (entry["experiment_key"], entry["version"])
                    totals[key] = totals.get(key, 0) + entry["signed_net_amount"]

        batch = conn.execute(
            "SELECT * FROM settlement_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        payload = _batch_payload(conn, batch)
        # Include the freshly built lines even when empty, so the response of
        # an empty batch is explicit and confirmable.
        payload["lines"] = lines
        payload["totals"] = [
            {
                "experiment_key": experiment_key,
                "version": variant,
                "signed_net_amount": amount,
            }
            for (experiment_key, variant), amount in sorted(totals.items())
        ]
        return payload


def _build_line(
    conn: sqlite3.Connection,
    new: sqlite3.Row,
    old: sqlite3.Row | None,
) -> dict[str, Any]:
    old_experiment_id = old["attributed_experiment_id"] if old is not None else None
    old_variant = old["attributed_variant"] if old is not None else None
    old_net = old["net_amount"] if old is not None else None

    old_attr = _attribution_payload(conn, old_experiment_id, old_variant)
    new_attr = _attribution_payload(
        conn, new["attributed_experiment_id"], new["attributed_variant"]
    )

    old_key = (
        (old_experiment_id, old_variant) if old_experiment_id is not None else None
    )
    new_key = (
        (new["attributed_experiment_id"], new["attributed_variant"])
        if new["attributed_experiment_id"] is not None
        else None
    )

    entries: list[dict[str, Any]] = []
    if old_key is not None and old_key != new_key and old_net:
        # The version moved: reverse the old amount out of the old version.
        entries.append(
            {
                "experiment_key": old_attr["experiment_key"],
                "version": old_variant,
                "signed_net_amount": -old_net,
            }
        )
    if new_key is not None:
        if old_key == new_key:
            # Same version: only the net change is posted.
            delta = new["net_amount"] - (old_net or 0)
            if delta:
                entries.append(
                    {
                        "experiment_key": new_attr["experiment_key"],
                        "version": new["attributed_variant"],
                        "signed_net_amount": delta,
                    }
                )
        elif new["net_amount"]:
            # New attribution (or a move from "unattributed"): post in full.
            entries.append(
                {
                    "experiment_key": new_attr["experiment_key"],
                    "version": new["attributed_variant"],
                    "signed_net_amount": new["net_amount"],
                }
            )

    return {
        "old_revision": old["revision"] if old is not None else None,
        "old_experiment_id": old_experiment_id,
        "old_variant": old_variant,
        "old_net_amount": old_net,
        "new_revision": new["revision"],
        "new_experiment_id": new["attributed_experiment_id"],
        "new_variant": new["attributed_variant"],
        "new_net_amount": new["net_amount"],
        "old_payload": (
            None
            if old is None
            else {
                "attribution": old_attr,
                "net_amount": old_net,
                "revision": old["revision"],
            }
        ),
        "new_payload": {
            "attribution": new_attr,
            "net_amount": new["net_amount"],
            "revision": new["revision"],
        },
        "entries": entries,
    }


def _batch_summary(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "batch_id": row["batch_key"],
        "seq": row["seq"],
        "opened_at": iso_us(row["opened_at_us"]),
        "closed_at": iso_us(row["closed_at_us"]),
        "previous_watermark_us": row["previous_watermark_us"],
        "watermark_us": row["watermark_us"],
    }


def _batch_payload(conn: sqlite3.Connection, batch: sqlite3.Row) -> dict[str, Any]:
    payload = _batch_summary(batch)
    line_rows = conn.execute(
        "SELECT * FROM settlement_batch_lines WHERE batch_id = ? ORDER BY id",
        (batch["id"],),
    ).fetchall()

    lines: list[dict[str, Any]] = []
    totals: dict[tuple[str, str], int] = {}
    for line_row in line_rows:
        line = _stored_line_payload(conn, line_row)
        if line["entries"]:
            lines.append(line)
            for entry in line["entries"]:
                key = (entry["experiment_key"], entry["version"])
                totals[key] = totals.get(key, 0) + entry["signed_net_amount"]

    payload["lines"] = lines
    payload["totals"] = [
        {
            "experiment_key": experiment_key,
            "version": variant,
            "signed_net_amount": amount,
        }
        for (experiment_key, variant), amount in sorted(totals.items())
    ]
    return payload


def _stored_line_payload(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> dict[str, Any]:
    old_attr = _attribution_payload(
        conn, row["old_experiment_id"], row["old_variant"]
    )
    new_attr = _attribution_payload(
        conn, row["new_experiment_id"], row["new_variant"]
    )

    old_key = (
        (row["old_experiment_id"], row["old_variant"])
        if row["old_experiment_id"] is not None
        else None
    )
    new_key = (
        (row["new_experiment_id"], row["new_variant"])
        if row["new_experiment_id"] is not None
        else None
    )

    entries: list[dict[str, Any]] = []
    if old_key is not None and old_key != new_key and row["old_net_amount"]:
        entries.append(
            {
                "experiment_key": old_attr["experiment_key"],
                "version": row["old_variant"],
                "signed_net_amount": -row["old_net_amount"],
            }
        )
    if new_key is not None:
        if old_key == new_key:
            delta = row["new_net_amount"] - (row["old_net_amount"] or 0)
            if delta:
                entries.append(
                    {
                        "experiment_key": new_attr["experiment_key"],
                        "version": row["new_variant"],
                        "signed_net_amount": delta,
                    }
                )
        elif row["new_net_amount"]:
            entries.append(
                {
                    "experiment_key": new_attr["experiment_key"],
                    "version": row["new_variant"],
                    "signed_net_amount": row["new_net_amount"],
                }
            )

    return {
        "order_id": row["order_id"],
        "old": (
            None
            if row["old_net_amount"] is None
            else {
                "attribution": old_attr,
                "net_amount": row["old_net_amount"],
                "revision": row["old_revision"],
            }
        ),
        "new": {
            "attribution": new_attr,
            "net_amount": row["new_net_amount"],
            "revision": row["new_revision"],
        },
        "entries": entries,
    }
