"""Identity groups and the admin merge operation.

The product's identity system decides that two stable visitor ids are the
same person; this service only records that decision and folds the two
*identity groups* together.  It never performs identification itself and it
never splits a group.

Storage model (see also the schema in :mod:`experiment_gate.db`):

* ``identity_groups`` -- one row per merged person, carrying the surviving
  ``primary_visitor_id``;
* ``identity_members`` -- one row per visitor id that belongs to a group.
  A visitor without a row is a singleton group consisting of itself.

Every helper here assumes the caller already holds the relevant transaction
(``BEGIN IMMEDIATE`` for writes).  Historical business rows keep their original
visitor id: merging only changes membership, never the history itself.

The experiment-side folding (void permits, converge reserved versions) lives
in :mod:`experiment_gate.service` and the trial-gift folding (one live
registration/one voucher per campaign, queue handling) lives in
:mod:`experiment_gate.trial_gift`; :func:`merge_identities` orchestrates both
inside a single serialized transaction so any concurrent claim, confirmation,
registration or redemption observes either the complete pre-merge or the
complete post-merge state.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import read_transaction, write_transaction
from .errors import NotFound


# ---------------------------------------------------------------------------
# Membership lookups (call inside any transaction)
# ---------------------------------------------------------------------------


def get_group_id(conn: sqlite3.Connection, visitor_id: str) -> int | None:
    """Return the live group id of a visitor, or ``None`` for a singleton."""

    row = conn.execute(
        "SELECT group_id FROM identity_members WHERE visitor_id = ?",
        (visitor_id,),
    ).fetchone()
    return None if row is None else int(row["group_id"])


def group_members(conn: sqlite3.Connection, group_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT visitor_id FROM identity_members WHERE group_id = ? ORDER BY visitor_id",
        (group_id,),
    ).fetchall()
    return [row["visitor_id"] for row in rows]


def resolve_members(conn: sqlite3.Connection, visitor_id: str) -> list[str]:
    """All visitor ids that must be treated as the same person.

    A visitor that was never part of a merge resolves to a singleton list, so
    callers can always query "the whole person" without special-casing.
    """

    group_id = get_group_id(conn, visitor_id)
    if group_id is None:
        return [visitor_id]
    members = group_members(conn, group_id)
    # Defensive: membership rows always exist for a live group.
    return members or [visitor_id]


def get_group(conn: sqlite3.Connection, group_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM identity_groups WHERE id = ?", (group_id,)
    ).fetchone()
    if row is None:  # pragma: no cover - defensive
        raise NotFound("identity group does not exist")
    return row


def get_or_create_group(
    conn: sqlite3.Connection, visitor_id: str, now_us: int
) -> tuple[sqlite3.Row, bool]:
    """Resolve the group of ``visitor_id``, creating a singleton if unknown."""

    group_id = get_group_id(conn, visitor_id)
    if group_id is not None:
        return get_group(conn, group_id), False

    cur = conn.execute(
        "INSERT INTO identity_groups (primary_visitor_id, created_at_us, updated_at_us)"
        " VALUES (?, ?, ?)",
        (visitor_id, now_us, now_us),
    )
    new_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO identity_members (group_id, visitor_id, merged_at_us)"
        " VALUES (?, ?, ?)",
        (new_id, visitor_id, now_us),
    )
    return get_group(conn, new_id), True


def identity_payload(
    conn: sqlite3.Connection, visitor_id: str
) -> dict[str, Any]:
    """Serializable description of the person behind one visitor id."""

    group_id = get_group_id(conn, visitor_id)
    if group_id is None:
        return {
            "merged": False,
            "primary_visitor_id": visitor_id,
            "members": [visitor_id],
            "member_count": 1,
        }
    group = get_group(conn, group_id)
    members = group_members(conn, group_id)
    return {
        "merged": True,
        "group_id": group_id,
        "primary_visitor_id": group["primary_visitor_id"],
        "members": members,
        "member_count": len(members),
    }


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


def _move_members(
    conn: sqlite3.Connection,
    *,
    source_group_id: int,
    target_group_id: int,
    now_us: int,
) -> list[str]:
    members = group_members(conn, source_group_id)
    # The PRIMARY KEY on identity_members.visitor_id guarantees no id can be
    # in two groups; the two group sets are disjoint by construction.
    conn.executemany(
        "UPDATE identity_members SET group_id = ?, merged_at_us = ?"
        " WHERE visitor_id = ?",
        [(target_group_id, now_us, member) for member in members],
    )
    conn.execute(
        "DELETE FROM identity_groups WHERE id = ?", (source_group_id,)
    )
    return members


def merge_identities(
    conn: sqlite3.Connection,
    *,
    source_visitor_id: str,
    keep_visitor_id: str,
    now_us: int,
) -> dict[str, Any]:
    """Merge the two identity groups behind two visitor ids.

    The kept group's current primary id always survives.  Repeating the call
    when both ids already share a group is a pure idempotent no-op: no permit,
    exposure, registration or voucher changes.  When the two groups each hold
    a redeemed trial-gift voucher for the same campaign the whole merge is
    rejected and the transaction rolls back, leaving both sides untouched.
    """

    if source_visitor_id == keep_visitor_id:
        with write_transaction(conn):
            group, _ = get_or_create_group(conn, source_visitor_id, now_us)
            return _result_payload(
                conn,
                group=group,
                source_visitor_id=source_visitor_id,
                keep_visitor_id=keep_visitor_id,
                idempotent=True,
                experiment=None,
                gift=None,
                log_id=None,
                now_us=now_us,
            )

    # Imported lazily: both modules import this one for membership lookups.
    from . import service, trial_gift

    with write_transaction(conn):
        source_group, _ = get_or_create_group(conn, source_visitor_id, now_us)
        target_group, _ = get_or_create_group(conn, keep_visitor_id, now_us)

        source_group_id = int(source_group["id"])
        target_group_id = int(target_group["id"])

        if source_group_id == target_group_id:
            # Same person already: the request must not void newly issued
            # permits or change any registration.
            return _result_payload(
                conn,
                group=get_group(conn, target_group_id),
                source_visitor_id=source_visitor_id,
                keep_visitor_id=keep_visitor_id,
                idempotent=True,
                experiment=None,
                gift=None,
                log_id=None,
                now_us=now_us,
            )

        source_members = group_members(conn, source_group_id)
        target_members = group_members(conn, target_group_id)
        affected_members = sorted(set(source_members) | set(target_members))

        # Trial-gift folding runs *before* any structural change and raises a
        # Conflict (gift_already_redeemed) when both groups redeemed the same
        # campaign; the surrounding transaction then rolls everything back.
        gift_summary = trial_gift.merge_gift_state(
            conn,
            source_group_id=source_group_id,
            target_group_id=target_group_id,
            source_members=source_members,
            target_members=target_members,
            now_us=now_us,
        )

        # Experiment folding: history (exposures, tags, timestamps, original
        # visitor ids) is immutable; unconfirmed permits of both groups are
        # voided and reserved versions converge on the person-level variant.
        experiment_summary = service.merge_experiment_state(
            conn,
            affected_members=affected_members,
            now_us=now_us,
        )

        # The kept group's current primary id is the surviving main id.
        surviving_primary = target_group["primary_visitor_id"]
        conn.execute(
            "UPDATE identity_groups SET updated_at_us = ? WHERE id = ?",
            (now_us, target_group_id),
        )
        _move_members(
            conn,
            source_group_id=source_group_id,
            target_group_id=target_group_id,
            now_us=now_us,
        )

        log_cur = conn.execute(
            "INSERT INTO identity_merge_log"
            " (source_visitor_id, keep_visitor_id, source_group_id,"
            "  target_group_id, result_primary_visitor_id, merged_at_us)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                source_visitor_id,
                keep_visitor_id,
                source_group_id,
                target_group_id,
                surviving_primary,
                now_us,
            ),
        )

        final_group = get_group(conn, target_group_id)
        return _result_payload(
            conn,
            group=final_group,
            source_visitor_id=source_visitor_id,
            keep_visitor_id=keep_visitor_id,
            idempotent=False,
            experiment=experiment_summary,
            gift=gift_summary,
            log_id=int(log_cur.lastrowid),
            now_us=now_us,
        )


def _result_payload(
    conn: sqlite3.Connection,
    *,
    group: sqlite3.Row,
    source_visitor_id: str,
    keep_visitor_id: str,
    idempotent: bool,
    experiment: dict[str, Any] | None,
    gift: dict[str, Any] | None,
    log_id: int | None,
    now_us: int,
) -> dict[str, Any]:
    members = group_members(conn, int(group["id"]))
    return {
        "merged": not idempotent,
        "idempotent": idempotent,
        "primary_visitor_id": group["primary_visitor_id"],
        "group_id": int(group["id"]),
        "members": members,
        "member_count": len(members),
        "source_visitor_id": source_visitor_id,
        "keep_visitor_id": keep_visitor_id,
        "identity": {
            "group_id": int(group["id"]),
            "primary_visitor_id": group["primary_visitor_id"],
            "members": members,
            "member_count": len(members),
        },
        "experiment": experiment or {"voided_permits": 0},
        "trial_gift": gift or {"campaigns": []},
        "merge_log_id": log_id,
        "server_time_us": now_us,
    }


def get_identity(conn: sqlite3.Connection, visitor_id: str) -> dict[str, Any]:
    """Read-side identity description (runs its own read transaction)."""

    with read_transaction(conn):
        return identity_payload(conn, visitor_id)
