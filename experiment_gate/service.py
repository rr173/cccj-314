"""Core experiment-gate logic.

Design in one paragraph: every write happens inside ``BEGIN IMMEDIATE`` (see
``db.write_transaction``), which SQLite serializes across connections.  Claim
and confirm therefore each observe a consistent snapshot and cannot interleave
with an admin tag edit, a pause or another confirmation.  Conflict checks are
direct tag intersections only -- there is no transitive closure -- and are
computed differently depending on the evidence:

* confirmed exposure -> snapshot tags taken when it was confirmed;
* active unconfirmed permit -> the experiment's *current* tags;
* expiring permit -> no longer blocks (lazy ``status='expired'``);
* paused experiment -> all of its unconfirmed permits become ``voided``.

A confirmation re-checks conflicts against *confirmed exposures only*; two
unconfirmed permits that became mutually exclusive after a concurrent tag edit
are resolved first-confirm-wins.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from .db import read_transaction, write_transaction
from .errors import (
    Conflict,
    ExperimentPaused,
    NotFound,
    PermitRejected,
    VisitorConflict,
)

DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 3600

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def iso_us(microseconds: int) -> str:
    return (
        (_EPOCH + timedelta(microseconds=microseconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _tags_of(row: sqlite3.Row, column: str = "tags_json") -> list[str]:
    return json.loads(row[column])


def _intersection(a: Iterable[str], b: Iterable[str]) -> list[str]:
    return sorted(set(a) & set(b))


def _variant_for(
    round_id: int, experiment_key: str, visitor_id: str, variants: Sequence[str]
) -> str:
    """Deterministic, uniformly distributed version assignment.

    Hashing (round, key, visitor) rather than, say, a row id keeps the
    reservation stable across permit expiry, pausing and re-claims.  Because
    candidate variants are immutable after experiment creation, the result for
    a given visitor never changes during the round.
    """

    material = f"experiment-gate/v1|{round_id}|{experiment_key}|{visitor_id}"
    digest = hashlib.blake2b(material.encode("utf-8"), digest_size=8).digest()
    return variants[int.from_bytes(digest, "big") % len(variants)]


def _experiment_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "key": row["key"],
        "name": row["name"],
        "status": row["status"],
        "variants": json.loads(row["variants_json"]),
        "tags": json.loads(row["tags_json"]),
        "created_at": iso_us(row["created_at_us"]),
        "updated_at": iso_us(row["updated_at_us"]),
    }


def _exposure_payload(row: sqlite3.Row, experiment_key: str | None = None) -> dict[str, Any]:
    payload = {
        "exposure_id": row["id"],
        "visitor_id": row["visitor_id"],
        "variant": row["variant"],
        "tags": json.loads(row["tags_json"]),
        "confirmed_at": iso_us(row["confirmed_at_us"]),
        "experiment_id": row["experiment_id"],
    }
    if experiment_key is not None:
        payload["experiment_key"] = experiment_key
    return payload


def _permit_read_payload(row: sqlite3.Row, now_us: int) -> dict[str, Any]:
    status = row["status"]
    if status == "active" and row["expires_at_us"] <= now_us:
        status = "expired"
    return {
        "permit_id": row["id"],
        "variant": row["variant"],
        "status": status,
        "issued_at": iso_us(row["issued_at_us"]),
        "expires_at": iso_us(row["expires_at_us"]),
        "confirmed_at": iso_us(row["confirmed_at_us"]) if row["confirmed_at_us"] else None,
        "voided_reason": row["voided_reason"],
    }


def _claim_payload(
    permit_row: sqlite3.Row,
    experiment_row: sqlite3.Row,
    now_us: int,
    *,
    token: str,
    reused: bool,
) -> dict[str, Any]:
    return {
        "state": "permit",
        "permit_token": token,
        "experiment_key": experiment_row["key"],
        "experiment_name": experiment_row["name"],
        "visitor_id": permit_row["visitor_id"],
        "variant": permit_row["variant"],
        "issued_at": iso_us(permit_row["issued_at_us"]),
        "expires_at": iso_us(permit_row["expires_at_us"]),
        "expires_at_us": permit_row["expires_at_us"],
        "server_time": iso_us(now_us),
        "server_time_us": now_us,
        # True when an already-active permit for the same experiment was
        # returned instead of issuing another one.  The variant is identical.
        "reused_active_permit": reused,
    }


def _already_exposed_payload(
    exposure_row: sqlite3.Row, experiment_row: sqlite3.Row, now_us: int
) -> dict[str, Any]:
    """Re-claim of an experiment the visitor has already had confirmed.

    The variant is the one reserved and confirmed earlier; it can never change
    during the round.  No permit token is handed out, so the frontend renders
    the confirmed version instead of presenting afresh.
    """

    return {
        "state": "already_exposed",
        "permit_token": None,
        "experiment_key": experiment_row["key"],
        "experiment_name": experiment_row["name"],
        "visitor_id": exposure_row["visitor_id"],
        "variant": exposure_row["variant"],
        "issued_at": None,
        "expires_at": None,
        "expires_at_us": None,
        "server_time": iso_us(now_us),
        "server_time_us": now_us,
        "reused_active_permit": False,
        "confirmed_exposure": _exposure_payload(
            exposure_row, experiment_key=experiment_row["key"]
        ),
    }


def _safe_equals(left: str, right: str) -> bool:
    """Constant-time comparison that tolerates non-ASCII visitor ids.

    ``hmac.compare_digest`` rejects non-ASCII ``str`` operands, so compare the
    UTF-8 bytes instead of letting a unicode visitor id raise a 500.
    """

    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _expire_stale_permits(conn: sqlite3.Connection, now_us: int) -> int:
    cur = conn.execute(
        "UPDATE permits SET status = 'expired' "
        "WHERE status = 'active' AND expires_at_us <= ?",
        (now_us,),
    )
    return cur.rowcount


def _round_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM rounds WHERE id = 1").fetchone()
    if row is None:  # pragma: no cover - init_db always inserts it
        raise RuntimeError("database is not initialised")
    return row["id"]


def _get_experiment(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM experiments WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise NotFound(f"experiment {key!r} does not exist")
    return row


def _get_or_create_assignment(
    conn: sqlite3.Connection,
    round_id: int,
    experiment_row: sqlite3.Row,
    visitor_id: str,
    now_us: int,
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM assignments WHERE experiment_id = ? AND visitor_id = ?",
        (experiment_row["id"], visitor_id),
    ).fetchone()
    if row is not None:
        return row

    variants = json.loads(experiment_row["variants_json"])
    variant = _variant_for(round_id, experiment_row["key"], visitor_id, variants)
    conn.execute(
        "INSERT INTO assignments"
        " (round_id, experiment_id, visitor_id, variant, assigned_at_us)"
        " VALUES (?, ?, ?, ?, ?)",
        (round_id, experiment_row["id"], visitor_id, variant, now_us),
    )
    return conn.execute(
        "SELECT * FROM assignments WHERE experiment_id = ? AND visitor_id = ?",
        (experiment_row["id"], visitor_id),
    ).fetchone()


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------


def _exposure_conflicts(
    conn: sqlite3.Connection,
    visitor_id: str,
    experiment_row: sqlite3.Row,
) -> list[dict[str, Any]]:
    """Confirmed exposures constrain using the tags snapshotted at confirmation."""

    candidate_tags = set(_tags_of(experiment_row))
    rows = conn.execute(
        "SELECT e.*, x.key AS experiment_key, x.name AS experiment_name"
        " FROM exposures e JOIN experiments x ON x.id = e.experiment_id"
        " WHERE e.visitor_id = ? AND e.experiment_id <> ?"
        " ORDER BY e.id",
        (visitor_id, experiment_row["id"]),
    ).fetchall()

    conflicts: list[dict[str, Any]] = []
    for row in rows:
        shared = _intersection(candidate_tags, json.loads(row["tags_json"]))
        if shared:
            conflicts.append(
                {
                    "experiment_key": row["experiment_key"],
                    "experiment_name": row["experiment_name"],
                    "reason": "confirmed_exposure",
                    "shared_tags": shared,
                    "variant": row["variant"],
                    "confirmed_at": iso_us(row["confirmed_at_us"]),
                }
            )
    return conflicts


def _active_permit_conflicts(
    conn: sqlite3.Connection,
    visitor_id: str,
    experiment_row: sqlite3.Row,
    now_us: int,
) -> list[dict[str, Any]]:
    """Unconfirmed permits constrain using their experiment's current tags."""

    candidate_tags = set(_tags_of(experiment_row))
    rows = conn.execute(
        "SELECT p.*, x.key AS experiment_key, x.name AS experiment_name,"
        "       x.tags_json AS experiment_tags_json"
        " FROM permits p JOIN experiments x ON x.id = p.experiment_id"
        " WHERE p.visitor_id = ? AND p.experiment_id <> ?"
        "   AND p.status = 'active' AND p.expires_at_us > ?"
        " ORDER BY p.id",
        (visitor_id, experiment_row["id"], now_us),
    ).fetchall()

    conflicts: list[dict[str, Any]] = []
    for row in rows:
        shared = _intersection(candidate_tags, json.loads(row["experiment_tags_json"]))
        if shared:
            conflicts.append(
                {
                    "experiment_key": row["experiment_key"],
                    "experiment_name": row["experiment_name"],
                    "reason": "active_permit",
                    "permit_id": row["id"],
                    "shared_tags": shared,
                    "expires_at": iso_us(row["expires_at_us"]),
                }
            )
    return conflicts


def _claim_conflicts(
    conn: sqlite3.Connection,
    visitor_id: str,
    experiment_row: sqlite3.Row,
    now_us: int,
) -> list[dict[str, Any]]:
    return _exposure_conflicts(conn, visitor_id, experiment_row) + _active_permit_conflicts(
        conn, visitor_id, experiment_row, now_us
    )


# ---------------------------------------------------------------------------
# Visitor-facing operations
# ---------------------------------------------------------------------------


def claim_permit(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    experiment_key: str,
    now_us: int,
    ttl_seconds: int | None = None,
    default_ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> dict[str, Any]:
    """Reserve the visitor's stable variant and issue a time-boxed permit.

    Re-claiming the same experiment is idempotent while the permit is still
    active; after expiry or voiding a fresh permit is issued but the reserved
    variant is unchanged.
    """

    ttl = default_ttl_seconds if ttl_seconds is None else ttl_seconds
    if ttl < 1 or ttl > MAX_TTL_SECONDS:
        raise ValueError("ttl_seconds out of range")

    with write_transaction(conn):
        round_id = _round_id(conn)
        experiment = _get_experiment(conn, experiment_key)
        _expire_stale_permits(conn, now_us)

        # A paused experiment is off: it issues no permits and does not
        # authorise presentation, even to a visitor it already exposed.  The
        # earlier exposure itself is never erased and keeps excluding the
        # visitor from conflicting experiments.
        if experiment["status"] != "active":
            raise ExperimentPaused(
                f"experiment {experiment_key!r} is paused; no permit may be issued",
                details={"experiment_key": experiment_key},
            )

        exposure = conn.execute(
            "SELECT * FROM exposures WHERE experiment_id = ? AND visitor_id = ?",
            (experiment["id"], visitor_id),
        ).fetchone()
        if exposure is not None:
            # A confirmed exposure is the strongest fact in the round.  A
            # re-claim cannot mint a permit or change the variant; the
            # frontend renders the already-confirmed version directly.
            return _already_exposed_payload(exposure, experiment, now_us)

        existing = conn.execute(
            "SELECT * FROM permits WHERE experiment_id = ? AND visitor_id = ?"
            " AND status = 'active' AND expires_at_us > ?"
            " ORDER BY id DESC LIMIT 1",
            (experiment["id"], visitor_id, now_us),
        ).fetchone()
        if existing is not None:
            # Idempotent re-claim: the same permit, expiry and variant come
            # back unchanged.  Nothing about the visitor's version may move.
            return _claim_payload(
                existing, experiment, now_us, token=existing["token"], reused=True
            )
        conflicts = _claim_conflicts(conn, visitor_id, experiment, now_us)
        if conflicts:
            raise VisitorConflict(
                "visitor is already engaged with a mutually exclusive experiment",
                details={"experiment_key": experiment_key, "conflicts": conflicts},
            )

        assignment = _get_or_create_assignment(
            conn, round_id, experiment, visitor_id, now_us
        )
        token = secrets.token_urlsafe(32)
        expires_at_us = now_us + ttl * 1_000_000
        conn.execute(
            "INSERT INTO permits"
            " (round_id, token, experiment_id, visitor_id, variant,"
            "  issued_at_us, expires_at_us, status)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'active')",
            (
                round_id,
                token,
                experiment["id"],
                visitor_id,
                assignment["variant"],
                now_us,
                expires_at_us,
            ),
        )
        permit = conn.execute(
            "SELECT * FROM permits WHERE token = ?", (token,)
        ).fetchone()
        return _claim_payload(permit, experiment, now_us, token=token, reused=False)


def confirm_exposure(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    permit_token: str,
    now_us: int,
) -> dict[str, Any]:
    """Consume a permit and record the confirmed exposure.

    The permit is single-use.  Before it is consumed the gate re-checks that
    presenting is still allowed; that re-check compares against confirmed
    exposures only, so the first of two newly-conflicting unconfirmed permits
    to confirm wins and the other can never confirm.
    """

    with write_transaction(conn):
        permit = conn.execute(
            "SELECT * FROM permits WHERE token = ?", (permit_token,)
        ).fetchone()
        if permit is None:
            raise PermitRejected(
                "permit is unknown", code="permit_not_found", details=None
            )
        if not _safe_equals(permit["visitor_id"], visitor_id):
            raise PermitRejected(
                "permit does not belong to this visitor", code="permit_visitor_mismatch"
            )

        # A permit confirms at most one exposure.  The response to the first
        # confirmation may be lost, so the rejection names the exposure that
        # was recorded; the frontend can read the visitor state rather than
        # presenting a second time through this permit.
        if permit["status"] == "consumed":
            exposure = conn.execute(
                "SELECT * FROM exposures WHERE permit_id = ?", (permit["id"],)
            ).fetchone()
            raise PermitRejected(
                "permit has already been used to confirm an exposure",
                code="permit_used",
                details={
                    "permit_id": permit["id"],
                    "exposure_id": exposure["id"] if exposure is not None else None,
                    "variant": exposure["variant"] if exposure is not None else None,
                    "confirmed_at": (
                        iso_us(exposure["confirmed_at_us"])
                        if exposure is not None
                        else None
                    ),
                },
            )
        if permit["status"] == "voided":
            raise PermitRejected(
                "permit was voided",
                code="permit_voided",
                details={
                    "permit_id": permit["id"],
                    "reason": permit["voided_reason"],
                },
            )
        if permit["status"] == "expired" or permit["expires_at_us"] <= now_us:
            if permit["status"] == "active":
                conn.execute(
                    "UPDATE permits SET status = 'expired' WHERE id = ?",
                    (permit["id"],),
                )
            raise PermitRejected(
                "permit has expired",
                code="permit_expired",
                details={
                    "permit_id": permit["id"],
                    "expires_at": iso_us(permit["expires_at_us"]),
                },
            )

        experiment = conn.execute(
            "SELECT * FROM experiments WHERE id = ?", (permit["experiment_id"],)
        ).fetchone()
        if experiment["status"] != "active":
            raise ExperimentPaused(
                "experiment was paused before the exposure was confirmed",
                details={"experiment_key": experiment["key"]},
            )

        already = conn.execute(
            "SELECT * FROM exposures WHERE experiment_id = ? AND visitor_id = ?",
            (experiment["id"], visitor_id),
        ).fetchone()
        if already is not None:
            raise Conflict(
                "visitor has already confirmed an exposure for this experiment",
                code="already_exposed",
                details={
                    "experiment_key": experiment["key"],
                    "variant": already["variant"],
                },
            )

        conflicts = _exposure_conflicts(conn, visitor_id, experiment)
        if conflicts:
            raise VisitorConflict(
                "presenting this experiment now would conflict with a confirmed exposure",
                details={"experiment_key": experiment["key"], "conflicts": conflicts},
            )

        tags_snapshot = _tags_of(experiment)
        cur = conn.execute(
            "INSERT INTO exposures"
            " (round_id, permit_id, experiment_id, visitor_id, variant,"
            "  tags_json, confirmed_at_us)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                permit["round_id"],
                permit["id"],
                experiment["id"],
                visitor_id,
                permit["variant"],
                json.dumps(tags_snapshot),
                now_us,
            ),
        )
        conn.execute(
            "UPDATE permits SET status = 'consumed', confirmed_at_us = ? WHERE id = ?",
            (now_us, permit["id"]),
        )

        return {
            "confirmed": True,
            "exposure_id": cur.lastrowid,
            "experiment_key": experiment["key"],
            "experiment_name": experiment["name"],
            "visitor_id": visitor_id,
            "variant": permit["variant"],
            "tags": tags_snapshot,
            "tags_snapshot": tags_snapshot,
            "confirmed_at": iso_us(now_us),
            "confirmed_at_us": now_us,
            "permit_id": permit["id"],
        }


# ---------------------------------------------------------------------------
# Admin operations
# ---------------------------------------------------------------------------


def create_experiment(
    conn: sqlite3.Connection,
    *,
    key: str,
    name: str | None,
    variants: Sequence[str],
    tags: Sequence[str],
    now_us: int,
) -> dict[str, Any]:
    if not variants:
        raise ValueError("variants must not be empty")
    clean_variants = list(variants)
    if len(set(clean_variants)) != len(clean_variants):
        raise ValueError("variants must be unique")
    clean_tags = sorted(set(tags))

    with write_transaction(conn):
        round_id = _round_id(conn)
        exists = conn.execute(
            "SELECT id FROM experiments WHERE key = ?", (key,)
        ).fetchone()
        if exists is not None:
            raise Conflict(
                f"experiment {key!r} already exists",
                details={"experiment_key": key},
            )
        conn.execute(
            "INSERT INTO experiments"
            " (round_id, key, name, status, variants_json, tags_json,"
            "  created_at_us, updated_at_us)"
            " VALUES (?, ?, ?, 'active', ?, ?, ?, ?)",
            (
                round_id,
                key,
                name or key,
                json.dumps(clean_variants),
                json.dumps(clean_tags),
                now_us,
                now_us,
            ),
        )
        return _experiment_payload(_get_experiment(conn, key))


_UNSET: Any = object()


def update_experiment(
    conn: sqlite3.Connection,
    *,
    key: str,
    name: Any = _UNSET,
    tags: Any = _UNSET,
    now_us: int,
) -> dict[str, Any]:
    """Edit presentation metadata / mutually-exclusive tags.

    Candidate variants and the experiment key are immutable.  Confirmed
    exposures keep their tag snapshot; unconfirmed permits immediately use the
    new tags because conflict checks always read the live experiment row.
    """

    with write_transaction(conn):
        experiment = _get_experiment(conn, key)
        changes: list[str] = []
        values: list[Any] = []
        if name is not _UNSET:
            changes.append("name = ?")
            values.append(name)
        if tags is not _UNSET:
            changes.append("tags_json = ?")
            values.append(json.dumps(sorted(set(tags))))
        if not changes:
            return _experiment_payload(experiment)
        changes.append("updated_at_us = ?")
        values.append(now_us)
        values.append(experiment["id"])
        conn.execute(
            f"UPDATE experiments SET {', '.join(changes)} WHERE id = ?", values
        )
        return _experiment_payload(_get_experiment(conn, key))


def set_experiment_paused(
    conn: sqlite3.Connection, *, key: str, paused: bool, now_us: int
) -> dict[str, Any]:
    """Pause voids every unconfirmed permit of the experiment.

    Confirmed exposures are never touched, so they keep blocking conflicting
    experiments for the rest of the round.  Resuming re-opens claiming; voided
    permits remain unusable and the reserved variant is unchanged.
    """

    with write_transaction(conn):
        experiment = _get_experiment(conn, key)
        status = "paused" if paused else "active"
        conn.execute(
            "UPDATE experiments SET status = ?, updated_at_us = ? WHERE id = ?",
            (status, now_us, experiment["id"]),
        )
        voided = 0
        if paused:
            # Sweep first so a permit that lapsed on its own is reported as
            # expired rather than being mislabelled as voided by the pause.
            _expire_stale_permits(conn, now_us)
            cur = conn.execute(
                "UPDATE permits SET status = 'voided', voided_reason = 'experiment_paused',"
                "       voided_at_us = ?"
                " WHERE experiment_id = ? AND status = 'active'",
                (now_us, experiment["id"]),
            )
            voided = cur.rowcount
        return {
            "experiment": _experiment_payload(_get_experiment(conn, key)),
            "voided_permits": voided,
        }


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def get_round(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM rounds WHERE id = 1").fetchone()
    if row is None:  # pragma: no cover
        raise NotFound("round does not exist")
    return {
        "id": row["id"],
        "label": row["label"],
        "started_at": iso_us(row["started_at_us"]),
    }


def list_experiments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    with read_transaction(conn):
        rows = conn.execute("SELECT * FROM experiments ORDER BY key").fetchall()
        return [_experiment_payload(row) for row in rows]


def get_experiment(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    with read_transaction(conn):
        return _experiment_payload(_get_experiment(conn, key))


def visitor_state(
    conn: sqlite3.Connection, visitor_id: str, now_us: int
) -> dict[str, Any]:
    """Read what the gate holds for one visitor, keeping kinds distinct.

    ``reserved_variant`` is the stable version reservation, even when no
    permit is active.  ``confirmed_exposure`` is separate and carries the tag
    snapshot that constrains future experiments.  Permits are reported without
    their secret tokens.
    """

    with read_transaction(conn):
        round_info = get_round(conn)
        experiment_rows = conn.execute(
            "SELECT DISTINCT x.* FROM experiments x"
            " WHERE x.id IN ("
            "   SELECT experiment_id FROM assignments WHERE visitor_id = ?"
            "   UNION SELECT experiment_id FROM exposures WHERE visitor_id = ?"
            "   UNION SELECT experiment_id FROM permits WHERE visitor_id = ?"
            " ) ORDER BY x.key",
            (visitor_id, visitor_id, visitor_id),
        ).fetchall()

        entries: list[dict[str, Any]] = []
        for experiment in experiment_rows:
            assignment = conn.execute(
                "SELECT * FROM assignments WHERE experiment_id = ? AND visitor_id = ?",
                (experiment["id"], visitor_id),
            ).fetchone()
            exposure = conn.execute(
                "SELECT * FROM exposures WHERE experiment_id = ? AND visitor_id = ?",
                (experiment["id"], visitor_id),
            ).fetchone()
            permits = conn.execute(
                "SELECT * FROM permits WHERE experiment_id = ? AND visitor_id = ?"
                " ORDER BY id DESC",
                (experiment["id"], visitor_id),
            ).fetchall()

            entries.append(
                {
                    "experiment": _experiment_payload(experiment),
                    "reserved_variant": (
                        assignment["variant"] if assignment is not None else None
                    ),
                    "assigned_at": (
                        iso_us(assignment["assigned_at_us"])
                        if assignment is not None
                        else None
                    ),
                    "confirmed_exposure": (
                        _exposure_payload(exposure) if exposure is not None else None
                    ),
                    "permits": [_permit_read_payload(p, now_us) for p in permits],
                }
            )

        return {
            "visitor_id": visitor_id,
            "round": round_info,
            "experiments": entries,
        }


def experiment_reservations(
    conn: sqlite3.Connection, key: str, *, limit: int, offset: int
) -> dict[str, Any]:
    with read_transaction(conn):
        experiment = _get_experiment(conn, key)
        rows = conn.execute(
            "SELECT visitor_id, variant, assigned_at_us FROM assignments"
            " WHERE experiment_id = ? ORDER BY id LIMIT ? OFFSET ?",
            (experiment["id"], limit, offset),
        ).fetchall()
        return {
            "experiment_key": experiment["key"],
            "reservations": [
                {
                    "visitor_id": row["visitor_id"],
                    "variant": row["variant"],
                    "assigned_at": iso_us(row["assigned_at_us"]),
                }
                for row in rows
            ],
            "limit": limit,
            "offset": offset,
        }


def experiment_exposures(
    conn: sqlite3.Connection, key: str, *, limit: int, offset: int
) -> dict[str, Any]:
    with read_transaction(conn):
        experiment = _get_experiment(conn, key)
        rows = conn.execute(
            "SELECT * FROM exposures WHERE experiment_id = ?"
            " ORDER BY id LIMIT ? OFFSET ?",
            (experiment["id"], limit, offset),
        ).fetchall()
        return {
            "experiment_key": experiment["key"],
            "exposures": [
                _exposure_payload(row, experiment_key=experiment["key"])
                for row in rows
            ],
            "limit": limit,
            "offset": offset,
        }

# Trial-gift operations live in their own module because the feasibility and
# queue logic is substantial.  Re-exporting them here keeps the historical
# service entry point complete.
from .trial_gift import (  # noqa: E402,F401
    cancel_registration as cancel_gift_registration,
    cancel_registration as cancel_trial_gift,
    get_registration_status as get_gift_registration_status,
    get_registration_status as get_trial_gift_status,
    redeem_gift,
    redeem_gift as redeem_trial_gift,
    register_visitor as register_for_trial_gift,
    register_visitor as register_gift_visitor,
    update_pickup_point_capacity,
    update_pickup_point_capacity as set_gift_point_capacity,
    upsert_campaign as configure_trial_gift_campaign,
    upsert_campaign as create_gift_campaign,
    upsert_campaign as upsert_gift_campaign,
)
