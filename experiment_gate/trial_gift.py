"""Trial-gift campaign domain logic.

The important invariant is not a simple per-point counter.  A promise is
flexible: it can be redeemed at any pickup point the visitor accepted.  Before
issuing a new promise, and before accepting a redemption point, we therefore
check whether *all* live promises can simultaneously be assigned to points
without exceeding ``total_copies - redeemed_copies``.  This is a capacitated
bipartite matching problem and is checked with a small Dinic max-flow graph.

All functions open ``BEGIN IMMEDIATE`` transactions themselves.  Consequently
registration, cancellation, redemption and admin capacity changes are
serialized by SQLite and cannot observe half-finished matching checks.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from . import identities
from .db import write_transaction
from .errors import (
    Conflict,
    GiftCommitmentRejected,
    GiftNotEligible,
    GiftNotFound,
    GiftPointUnavailable,
    GiftValidationError,
)

DEFAULT_CAMPAIGN_KEY = "default"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UNSET: Any = object()


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def iso_us(microseconds: int | None) -> str | None:
    if microseconds is None:
        return None
    return (
        (_EPOCH + timedelta(microseconds=microseconds))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _first(data: Any, *names: str, default: Any = None) -> Any:
    if not isinstance(data, dict):
        return default
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return default


def _clean_text(value: Any, *, field: str, max_length: int = 200) -> str:
    if not isinstance(value, str):
        raise GiftValidationError(f"{field} must be a string")
    value = value.strip()
    if not value:
        raise GiftValidationError(f"{field} must not be blank")
    if len(value) > max_length:
        raise GiftValidationError(f"{field} must be at most {max_length} characters")
    return value


def _non_negative_int(value: Any, *, field: str) -> int:
    if isinstance(value, bool):
        raise GiftValidationError(f"{field} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise GiftValidationError(f"{field} must be an integer") from exc
    if number < 0:
        raise GiftValidationError(f"{field} must be >= 0")
    return number


def _positive_int(value: Any, *, field: str) -> int:
    number = _non_negative_int(value, field=field)
    if number <= 0:
        raise GiftValidationError(f"{field} must be > 0")
    return number


def _as_ref(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if not isinstance(value, str):
        raise GiftValidationError("identifiers must be strings or integers")
    value = value.strip()
    if not value:
        raise GiftValidationError("identifier must not be blank")
    return value


# ---------------------------------------------------------------------------
# Tiny Dinic max-flow implementation
# ---------------------------------------------------------------------------


class _Edge:
    __slots__ = ("to", "rev", "cap")

    def __init__(self, to: int, rev: int, cap: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap


class _Dinic:
    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, source: int, target: int, capacity: int) -> None:
        forward = _Edge(target, len(self.graph[target]), capacity)
        backward = _Edge(source, len(self.graph[source]), 0)
        self.graph[source].append(forward)
        self.graph[target].append(backward)

    def bfs(self, source: int, sink: int) -> bool:
        self.level = [-1] * self.n
        self.level[source] = 0
        queue: deque[int] = deque([source])
        while queue:
            node = queue.popleft()
            for edge in self.graph[node]:
                if edge.cap > 0 and self.level[edge.to] < 0:
                    self.level[edge.to] = self.level[node] + 1
                    queue.append(edge.to)
        return self.level[sink] >= 0

    def dfs(self, node: int, sink: int, pushed: int) -> int:
        if node == sink:
            return pushed
        while self.ptr[node] < len(self.graph[node]):
            edge = self.graph[node][self.ptr[node]]
            if edge.cap > 0 and self.level[edge.to] == self.level[node] + 1:
                flow = self.dfs(edge.to, sink, min(pushed, edge.cap))
                if flow:
                    edge.cap -= flow
                    self.graph[edge.to][edge.rev].cap += flow
                    return flow
            self.ptr[node] += 1
        return 0

    def max_flow(self, source: int, sink: int) -> int:
        total = 0
        infinite = 10**18
        while self.bfs(source, sink):
            self.ptr = [0] * self.n
            while True:
                pushed = self.dfs(source, sink, infinite)
                if pushed == 0:
                    break
                total += pushed
        return total


def matching_is_feasible(
    accepted_sets: Sequence[Iterable[int]],
    residual_capacities: dict[int, int],
) -> bool:
    """Return whether every promise can be assigned to one accepted point.

    ``residual_capacities[point_id]`` is the number of still-unredeemed copies
    at that point.  Redeemed copies have already been subtracted.
    """

    sets = [set(item) for item in accepted_sets]
    if not sets:
        return True
    if any(not item for item in sets):
        return False

    point_ids = sorted(residual_capacities)
    point_index = {point_id: i for i, point_id in enumerate(point_ids)}
    if any(any(point_id not in point_index for point_id in item) for item in sets):
        return False

    left_count = len(sets)
    right_count = len(point_ids)
    source = 0
    left_start = 1
    right_start = left_start + left_count
    sink = right_start + right_count
    dinic = _Dinic(sink + 1)

    for i, accepted in enumerate(sets):
        left_node = left_start + i
        dinic.add_edge(source, left_node, 1)
        for point_id in accepted:
            dinic.add_edge(left_node, right_start + point_index[point_id], 1)

    for j, point_id in enumerate(point_ids):
        capacity = max(0, int(residual_capacities[point_id]))
        if capacity:
            dinic.add_edge(right_start + j, sink, capacity)

    return dinic.max_flow(source, sink) == left_count


# ---------------------------------------------------------------------------
# Campaign lookup and serialization
# ---------------------------------------------------------------------------


def _get_campaign(conn: sqlite3.Connection, campaign_key: str | int | None) -> sqlite3.Row:
    ref = DEFAULT_CAMPAIGN_KEY if campaign_key in (None, "", "current", "active") else str(campaign_key)
    row = None
    if ref.isdigit():
        row = conn.execute("SELECT * FROM gift_campaigns WHERE id = ?", (int(ref),)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM gift_campaigns WHERE key = ?", (ref,)).fetchone()
    if row is None and ref == DEFAULT_CAMPAIGN_KEY:
        row = conn.execute("SELECT * FROM gift_campaigns ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise GiftNotFound("trial-gift campaign does not exist")
    return row


def _point_redeemed(conn: sqlite3.Connection, point_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM gift_vouchers WHERE pickup_point_id = ?",
        (point_id,),
    ).fetchone()
    return int(row["n"])


def _point_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    redeemed = _point_redeemed(conn, row["id"])
    total = int(row["total_copies"])
    return {
        "id": row["id"],
        "point_id": row["id"],
        "key": row["key"],
        "pickup_point_id": row["id"],
        "pickup_point_key": row["key"],
        "code": row["key"],
        "name": row["name"],
        "label": row["name"],
        "total_copies": total,
        "capacity": total,
        "quota": total,
        "redeemed_copies": redeemed,
        "redeemed": redeemed,
        "remaining_copies": total - redeemed,
        "remaining": total - redeemed,
    }


def _eligibility_payload(conn: sqlite3.Connection, campaign_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT gev.variant, e.key AS experiment_key, e.id AS experiment_id
        FROM gift_eligible_versions gev
        JOIN experiments e ON e.id = gev.experiment_id
        WHERE gev.campaign_id = ?
        ORDER BY e.key, gev.variant
        """,
        (campaign_id,),
    ).fetchall()
    return [
        {
            "experiment_id": row["experiment_id"],
            "experiment_key": row["experiment_key"],
            "key": row["experiment_key"],
            "variant": row["variant"],
            "version": row["variant"],
        }
        for row in rows
    ]


def campaign_payload(
    conn: sqlite3.Connection, campaign: sqlite3.Row, *, include_points: bool = True
) -> dict[str, Any]:
    ttl = int(campaign["commitment_ttl_seconds"])
    points: list[dict[str, Any]] = []
    if include_points:
        rows = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE campaign_id = ? ORDER BY id",
            (campaign["id"],),
        ).fetchall()
        points = [_point_payload(conn, row) for row in rows]
    return {
        "id": campaign["id"],
        "campaign_id": campaign["id"],
        "key": campaign["key"],
        "campaign_key": campaign["key"],
        "name": campaign["name"],
        "status": campaign["status"],
        "commitment_ttl_seconds": ttl,
        "promise_ttl_seconds": ttl,
        "ttl_seconds": ttl,
        "commitment_validity_seconds": ttl,
        "eligible_versions": _eligibility_payload(conn, campaign["id"]),
        "pickup_points": points,
        "points": points,
        "locations": points,
        "created_at": iso_us(campaign["created_at_us"]),
        "updated_at": iso_us(campaign["updated_at_us"]),
    }


def get_campaign(conn: sqlite3.Connection, campaign_key: str | None = None) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _expire_commitments(conn, int(campaign["id"]), _now_us())
        _advance_queue(conn, campaign, _now_us())
        return campaign_payload(conn, campaign)


def admin_campaign_report(
    conn: sqlite3.Connection, campaign_key: str | None, now_us: int
) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _prepare_campaign_state(conn, campaign, now_us)
        payload = campaign_payload(conn, campaign)
        counts = {
            status: conn.execute(
                "SELECT COUNT(*) AS n FROM gift_registrations WHERE campaign_id = ? AND status = ?",
                (campaign["id"], status),
            ).fetchone()["n"]
            for status in ("waiting", "promised", "redeemed", "cancelled", "expired")
        }
        payload["registration_counts"] = counts
        payload["server_time_us"] = now_us
        payload["server_time"] = iso_us(now_us)
        return payload


# ---------------------------------------------------------------------------
# Campaign configuration
# ---------------------------------------------------------------------------


def _normalize_eligibility_rules(
    conn: sqlite3.Connection, rules: Any
) -> list[tuple[int, str]]:
    if rules is None:
        return []
    if isinstance(rules, dict):
        looks_like_single_rule = any(
            key in rules
            for key in (
                "experiment_key",
                "experimentKey",
                "experiment_id",
                "experimentId",
                "experiment",
            )
        ) and any(
            key in rules
            for key in ("version", "variant", "versions", "variants")
        )
        if looks_like_single_rule:
            rules = [rules]
        else:
            rules = [
                {"experiment_key": key, "versions": values}
                for key, values in rules.items()
            ]
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)):
        raise GiftValidationError("eligible_versions must be a list")

    normalized: set[tuple[int, str]] = set()
    for raw in rules:
        if isinstance(raw, str):
            # A bare "experiment:variant" is accepted as a compact form.
            if ":" not in raw:
                raise GiftValidationError(
                    "eligible version strings must have the form experiment_key:version"
                )
            exp_ref, variant = raw.split(":", 1)
            raw = {"experiment_key": exp_ref, "version": variant}
        if not isinstance(raw, dict):
            raise GiftValidationError("each eligible version must be an object")

        experiment_raw = _first(
            raw, "experiment", "experiment_ref", default=None
        )
        exp_ref = _first(
            raw,
            "experiment_key",
            "experimentKey",
            "key",
            "experiment_id",
            "experimentId",
            default=experiment_raw if not isinstance(experiment_raw, dict) else None,
        )
        if isinstance(experiment_raw, dict) and exp_ref is None:
            exp_ref = _first(experiment_raw, "key", "experiment_key", "id")
        if exp_ref is None:
            raise GiftValidationError("eligible version requires experiment_key")

        exp_ref_text = _as_ref(exp_ref)
        experiment = None
        if exp_ref_text.isdigit():
            experiment = conn.execute(
                "SELECT * FROM experiments WHERE id = ?", (int(exp_ref_text),)
            ).fetchone()
        if experiment is None:
            experiment = conn.execute(
                "SELECT * FROM experiments WHERE key = ?", (exp_ref_text,)
            ).fetchone()
        if experiment is None:
            raise GiftValidationError(
                f"eligible experiment {exp_ref_text!r} does not exist"
            )

        variants: list[Any] = []
        for name in ("versions", "variants", "eligible_versions", "eligible_variants"):
            value = raw.get(name)
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                variants.extend(value)
        single = _first(
            raw,
            "version",
            "variant",
            "eligible_version",
            "eligible_variant",
            "version_name",
            "variant_name",
            "value",
        )
        if single is not None:
            variants.append(single)
        if not variants:
            raise GiftValidationError("eligible version requires version/variant")

        known_variants = set(json.loads(experiment["variants_json"]))
        for variant in variants:
            variant = _clean_text(variant, field="version", max_length=100)
            if variant not in known_variants:
                raise GiftValidationError(
                    f"experiment {experiment['key']!r} has no version {variant!r}"
                )
            normalized.add((int(experiment["id"]), variant))
    return sorted(normalized)


def _normalize_point_inputs(points: Any) -> list[dict[str, Any]]:
    if points is None:
        return []
    if isinstance(points, dict):
        looks_like_single_point = any(
            key in points
            for key in ("key", "point_key", "pickup_point_key", "id", "point_id")
        ) and any(
            key in points
            for key in (
                "total_copies",
                "capacity",
                "quota",
                "copies",
                "total",
                "stock",
            )
        )
        if looks_like_single_point:
            points = [points]
        else:
            # Accept {"store-a": 10} or {"store-a": {"name": ..., "capacity": 10}}.
            converted = []
            for key, value in points.items():
                if isinstance(value, dict):
                    item = dict(value)
                    item.setdefault("key", key)
                else:
                    item = {"key": key, "total_copies": value}
                converted.append(item)
            points = converted
    if not isinstance(points, Sequence) or isinstance(points, (str, bytes)):
        raise GiftValidationError("pickup_points must be a list")

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in points:
        if isinstance(raw, str):
            raw = {"key": raw}
        if not isinstance(raw, dict):
            raise GiftValidationError("each pickup point must be an object or key")
        key = _as_ref(
            _first(
                raw,
                "key",
                "pickup_point_key",
                "point_key",
                "code",
                "slug",
                "id",
                "pickup_point_id",
                "location_key",
                "location_id",
            )
        )
        if key in seen:
            raise GiftValidationError(f"duplicate pickup point {key!r}")
        seen.add(key)
        name = _first(raw, "name", "label", "title", "display_name", default=key)
        name = _clean_text(name, field="pickup point name", max_length=200)
        capacity = _first(
            raw,
            "total_copies",
            "totalCopies",
            "capacity",
            "quota",
            "copies",
            "total",
            "stock",
            "count",
            "limit",
        )
        capacity_value = None if capacity is None else _non_negative_int(
            capacity, field="total_copies"
        )
        result.append({"key": key, "name": name, "total_copies": capacity_value})
    return result


def upsert_campaign(
    conn: sqlite3.Connection,
    *,
    campaign_key: str | int | None = None,
    name: str | None = None,
    commitment_ttl_seconds: Any = _UNSET,
    eligible_rules: Any = _UNSET,
    pickup_points: Any = _UNSET,
    status: Any = _UNSET,
    now_us: int,
) -> dict[str, Any]:
    """Create or update the singleton campaign and its configuration."""

    with write_transaction(conn):
        key = DEFAULT_CAMPAIGN_KEY if campaign_key in (None, "") else _as_ref(campaign_key)
        existing = None
        if key.isdigit():
            existing = conn.execute(
                "SELECT * FROM gift_campaigns WHERE id = ?", (int(key),)
            ).fetchone()
        if existing is None:
            existing = conn.execute(
                "SELECT * FROM gift_campaigns WHERE key = ?", (key,)
            ).fetchone()
        if existing is None and key == DEFAULT_CAMPAIGN_KEY:
            existing = conn.execute(
                "SELECT * FROM gift_campaigns ORDER BY id LIMIT 1"
            ).fetchone()

        if existing is None:
            if commitment_ttl_seconds is _UNSET or commitment_ttl_seconds is None:
                raise GiftValidationError("commitment_ttl_seconds is required")
            ttl = _positive_int(
                commitment_ttl_seconds, field="commitment_ttl_seconds"
            )
            campaign_name = _clean_text(name or "Trial gift", field="name")
            cur = conn.execute(
                """
                INSERT INTO gift_campaigns
                    (key, name, status, commitment_ttl_seconds,
                     created_at_us, updated_at_us)
                VALUES (?, ?, 'active', ?, ?, ?)
                """,
                (key, campaign_name, ttl, now_us, now_us),
            )
            campaign_id = int(cur.lastrowid)
        else:
            campaign_id = int(existing["id"])
            ttl = int(existing["commitment_ttl_seconds"])
            changes: list[str] = []
            values: list[Any] = []
            if name is not None:
                changes.append("name = ?")
                values.append(_clean_text(name, field="name"))
            if commitment_ttl_seconds is not _UNSET and commitment_ttl_seconds is not None:
                ttl = _positive_int(
                    commitment_ttl_seconds, field="commitment_ttl_seconds"
                )
                changes.append("commitment_ttl_seconds = ?")
                values.append(ttl)
            if status is not _UNSET and status is not None:
                if status not in ("active", "paused", "closed"):
                    raise GiftValidationError("invalid campaign status")
                changes.append("status = ?")
                values.append(status)
            if changes:
                changes.append("updated_at_us = ?")
                values.extend([now_us, campaign_id])
                conn.execute(
                    f"UPDATE gift_campaigns SET {', '.join(changes)} WHERE id = ?",
                    values,
                )

        if eligible_rules is not _UNSET:
            rules = _normalize_eligibility_rules(conn, eligible_rules)
            conn.execute(
                "DELETE FROM gift_eligible_versions WHERE campaign_id = ?",
                (campaign_id,),
            )
            conn.executemany(
                """
                INSERT INTO gift_eligible_versions
                    (campaign_id, experiment_id, variant, created_at_us)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (campaign_id, experiment_id, variant, now_us)
                    for experiment_id, variant in rules
                ],
            )

        if pickup_points is not _UNSET:
            points = _normalize_point_inputs(pickup_points)
            for point in points:
                row = conn.execute(
                    "SELECT * FROM gift_pickup_points WHERE campaign_id = ? AND key = ?",
                    (campaign_id, point["key"]),
                ).fetchone()
                capacity = point["total_copies"]
                if row is None:
                    if capacity is None:
                        raise GiftValidationError(
                            f"pickup point {point['key']!r} requires total_copies"
                        )
                    conn.execute(
                        """
                        INSERT INTO gift_pickup_points
                            (campaign_id, key, name, total_copies,
                             created_at_us, updated_at_us)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            campaign_id,
                            point["key"],
                            point["name"],
                            capacity,
                            now_us,
                            now_us,
                        ),
                    )
                else:
                    new_capacity = int(row["total_copies"]) if capacity is None else capacity
                    redeemed = _point_redeemed(conn, int(row["id"]))
                    if new_capacity < redeemed:
                        raise Conflict(
                            "pickup point capacity cannot be below redeemed copies",
                            code="gift_capacity_below_redeemed",
                            details={
                                "pickup_point_key": point["key"],
                                "total_copies": new_capacity,
                                "redeemed_copies": redeemed,
                            },
                        )
                    conn.execute(
                        """
                        UPDATE gift_pickup_points
                        SET name = ?, total_copies = ?, updated_at_us = ?
                        WHERE id = ?
                        """,
                        (point["name"], new_capacity, now_us, row["id"]),
                    )

        campaign = conn.execute(
            "SELECT * FROM gift_campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        _expire_commitments(conn, campaign_id, now_us)
        feasible, details = _campaign_matching_state(conn, campaign_id)
        if not feasible:
            # Configuration writes in this transaction are rolled back by the
            # context manager, so an infeasible capacity edit cannot persist.
            raise Conflict(
                "pickup point capacities cannot cover all valid promises",
                code="gift_capacity_would_break_promises",
                details=details,
            )
        _advance_queue(conn, campaign, now_us)
        campaign = conn.execute(
            "SELECT * FROM gift_campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        return campaign_payload(conn, campaign)


# ---------------------------------------------------------------------------
# Expiry, capacity state and queue advancement
# ---------------------------------------------------------------------------


def _now_us() -> int:
    # Only used by read helpers that do not receive a clock in a few aliases.
    # HTTP and tests always pass an explicit time through the endpoint layer.
    from time import time

    return int(time() * 1_000_000)


def _expire_commitments(
    conn: sqlite3.Connection, campaign_id: int, now_us: int
) -> int:
    cur = conn.execute(
        """
        UPDATE gift_commitments
        SET status = 'expired', expired_at_us = ?
        WHERE campaign_id = ? AND status = 'active' AND expires_at_us <= ?
        """,
        (now_us, campaign_id, now_us),
    )
    conn.execute(
        """
        UPDATE gift_registrations
        SET status = 'expired', expired_at_us = ?, updated_at_us = ?
        WHERE campaign_id = ? AND status = 'promised'
          AND current_commitment_id IN (
              SELECT id FROM gift_commitments WHERE status = 'expired'
          )
        """,
        (now_us, now_us, campaign_id),
    )
    return int(cur.rowcount or 0)


def _residual_capacities(
    conn: sqlite3.Connection, campaign_id: int
) -> tuple[dict[int, int], list[sqlite3.Row]]:
    points = conn.execute(
        "SELECT * FROM gift_pickup_points WHERE campaign_id = ? ORDER BY id",
        (campaign_id,),
    ).fetchall()
    capacities: dict[int, int] = {}
    for point in points:
        capacities[int(point["id"])] = int(point["total_copies"]) - _point_redeemed(
            conn, int(point["id"])
        )
    return capacities, list(points)


def _active_commitment_sets(
    conn: sqlite3.Connection, campaign_id: int
) -> list[tuple[int, set[int]]]:
    rows = conn.execute(
        """
        SELECT c.id AS commitment_id, r.accepted_point_ids_json AS accepted_json
        FROM gift_commitments c
        JOIN gift_registrations r ON r.id = c.registration_id
        WHERE c.campaign_id = ? AND c.status = 'active'
        ORDER BY c.id
        """,
        (campaign_id,),
    ).fetchall()
    return [
        (int(row["commitment_id"]), {int(x) for x in json.loads(row["accepted_json"])})
        for row in rows
    ]


def _campaign_matching_state(
    conn: sqlite3.Connection, campaign_id: int
) -> tuple[bool, dict[str, Any]]:
    capacities, points = _residual_capacities(conn, campaign_id)
    active = _active_commitment_sets(conn, campaign_id)
    feasible = matching_is_feasible([item[1] for item in active], capacities)
    details = {
        "active_commitments": len(active),
        "residual_capacities": {
            point["key"]: capacities[int(point["id"])] for point in points
        },
    }
    return feasible, details


def _prepare_campaign_state(
    conn: sqlite3.Connection, campaign: sqlite3.Row, now_us: int
) -> None:
    _expire_commitments(conn, int(campaign["id"]), now_us)
    _advance_queue(conn, campaign, now_us)


def _advance_queue(
    conn: sqlite3.Connection, campaign: sqlite3.Row, now_us: int
) -> list[int]:
    """Issue promises to every in-order waiter that can currently be covered.

    A waiter that cannot be added is skipped but leaves its original
    ``queue_seq`` untouched.  Later waiters are still attempted.
    """

    campaign_id = int(campaign["id"])
    if campaign["status"] != "active":
        # A paused/closed campaign keeps existing promises and vouchers, but
        # does not mint new promises.  Campaign status is an optional admin
        # control; the requested lazy queue normally runs in active state.
        return []
    capacities, _ = _residual_capacities(conn, campaign_id)
    active = _active_commitment_sets(conn, campaign_id)
    active_sets = [accepted for _, accepted in active]

    waiting = conn.execute(
        """
        SELECT * FROM gift_registrations
        WHERE campaign_id = ? AND status = 'waiting'
        ORDER BY queue_seq, id
        """,
        (campaign_id,),
    ).fetchall()

    issued_ids: list[int] = []
    ttl_us = int(campaign["commitment_ttl_seconds"]) * 1_000_000
    for registration in waiting:
        accepted = {int(x) for x in json.loads(registration["accepted_point_ids_json"])}
        if not matching_is_feasible(active_sets + [accepted], capacities):
            continue

        token = secrets.token_urlsafe(32)
        expires_at_us = now_us + ttl_us
        cur = conn.execute(
            """
            INSERT INTO gift_commitments
                (campaign_id, registration_id, visitor_id, token, status,
                 issued_at_us, expires_at_us)
            VALUES (?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                campaign_id,
                registration["id"],
                registration["visitor_id"],
                token,
                now_us,
                expires_at_us,
            ),
        )
        commitment_id = int(cur.lastrowid)
        conn.execute(
            """
            UPDATE gift_registrations
            SET status = 'promised', current_commitment_id = ?, updated_at_us = ?
            WHERE id = ? AND status = 'waiting'
            """,
            (commitment_id, now_us, registration["id"]),
        )
        active_sets.append(accepted)
        issued_ids.append(commitment_id)
    return issued_ids


def _choice_is_feasible(
    conn: sqlite3.Connection,
    campaign_id: int,
    commitment_id: int,
    point_id: int,
) -> bool:
    capacities, _ = _residual_capacities(conn, campaign_id)
    if capacities.get(point_id, 0) < 1:
        return False
    capacities[point_id] -= 1
    others = [
        accepted
        for cid, accepted in _active_commitment_sets(conn, campaign_id)
        if cid != commitment_id
    ]
    return matching_is_feasible(others, capacities)


# ---------------------------------------------------------------------------
# Payloads
# ---------------------------------------------------------------------------


def _voucher_payload(conn: sqlite3.Connection, voucher: sqlite3.Row) -> dict[str, Any]:
    point = conn.execute(
        "SELECT * FROM gift_pickup_points WHERE id = ?",
        (voucher["pickup_point_id"],),
    ).fetchone()
    point_data = _point_payload(conn, point) if point is not None else None
    return {
        "id": voucher["id"],
        "voucher_id": voucher["id"],
        "code": voucher["code"],
        "voucher_code": voucher["code"],
        "redemption_code": voucher["code"],
        "visitor_id": voucher["visitor_id"],
        "campaign_id": voucher["campaign_id"],
        "commitment_id": voucher["commitment_id"],
        "registration_id": voucher["registration_id"],
        "pickup_point": point_data,
        "pickup_point_key": point["key"] if point is not None else None,
        "pickup_point_id": voucher["pickup_point_id"],
        "redeemed_at": iso_us(voucher["redeemed_at_us"]),
        "redeemed_at_us": voucher["redeemed_at_us"],
    }


def _with_nested_voucher(payload: dict[str, Any]) -> dict[str, Any]:
    payload["voucher"] = {key: value for key, value in payload.items() if key != "voucher"}
    return payload


def _commitment_payload(
    conn: sqlite3.Connection, commitment: sqlite3.Row
) -> dict[str, Any]:
    return {
        "id": commitment["id"],
        "commitment_id": commitment["id"],
        "token": commitment["token"],
        "commitment_token": commitment["token"],
        "promise_token": commitment["token"],
        "visitor_id": commitment["visitor_id"],
        "status": commitment["status"],
        "issued_at": iso_us(commitment["issued_at_us"]),
        "issued_at_us": commitment["issued_at_us"],
        "expires_at": iso_us(commitment["expires_at_us"]),
        "expires_at_us": commitment["expires_at_us"],
        "deadline": iso_us(commitment["expires_at_us"]),
        "commitment_deadline": iso_us(commitment["expires_at_us"]),
        "promise_expires_at": iso_us(commitment["expires_at_us"]),
        "expires_at_iso": iso_us(commitment["expires_at_us"]),
    }


def _available_point_payloads(
    conn: sqlite3.Connection,
    registration: sqlite3.Row,
    commitment: sqlite3.Row | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    accepted_ids = [int(x) for x in json.loads(registration["accepted_point_ids_json"])]
    all_points: list[dict[str, Any]] = []
    selectable: list[dict[str, Any]] = []
    for point_id in accepted_ids:
        point = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE id = ?", (point_id,)
        ).fetchone()
        if point is None:
            continue
        data = _point_payload(conn, point)
        feasible = False
        if commitment is not None and commitment["status"] == "active":
            feasible = _choice_is_feasible(
                conn, int(registration["campaign_id"]), int(commitment["id"]), point_id
            )
        data["currently_selectable"] = feasible
        data["selectable"] = feasible
        data["selectable_now"] = feasible
        data["available"] = feasible
        data["available_now"] = feasible
        data["currently_available"] = feasible
        data["can_redeem"] = feasible
        all_points.append(data)
        if feasible:
            selectable.append(data)
    return selectable, all_points


def registration_payload(
    conn: sqlite3.Connection,
    registration: sqlite3.Row,
    *,
    now_us: int,
    reused: bool = False,
) -> dict[str, Any]:
    campaign = conn.execute(
        "SELECT * FROM gift_campaigns WHERE id = ?", (registration["campaign_id"],)
    ).fetchone()
    accepted_ids = [int(x) for x in json.loads(registration["accepted_point_ids_json"])]
    accepted_rows = []
    for point_id in accepted_ids:
        row = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE id = ?", (point_id,)
        ).fetchone()
        if row is not None:
            accepted_rows.append(_point_payload(conn, row))

    commitment = None
    commitment_data = None
    if registration["current_commitment_id"] is not None:
        commitment = conn.execute(
            "SELECT * FROM gift_commitments WHERE id = ?",
            (registration["current_commitment_id"],),
        ).fetchone()
        if commitment is not None:
            commitment_data = _commitment_payload(conn, commitment)

    voucher = None
    voucher_row = conn.execute(
        "SELECT * FROM gift_vouchers WHERE registration_id = ?",
        (registration["id"],),
    ).fetchone()
    if voucher_row is not None:
        voucher = _voucher_payload(conn, voucher_row)

    available, accepted_with_flags = _available_point_payloads(
        conn, registration, commitment
    )
    waiting_ahead = 0
    if registration["status"] == "waiting":
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM gift_registrations
            WHERE campaign_id = ? AND status = 'waiting' AND queue_seq < ?
            """,
            (registration["campaign_id"], registration["queue_seq"]),
        ).fetchone()
        waiting_ahead = int(row["n"])

    expires_at_us = commitment["expires_at_us"] if commitment is not None else None
    base = {
        "id": registration["id"],
        "registration_id": registration["id"],
        "campaign_id": registration["campaign_id"],
        "campaign_key": campaign["key"] if campaign is not None else DEFAULT_CAMPAIGN_KEY,
        "visitor_id": registration["visitor_id"],
        "status": registration["status"],
        "state": registration["status"],
        "registration_status": registration["status"],
        "gift_status": registration["status"],
        "queue_seq": registration["queue_seq"],
        "queue_number": registration["queue_seq"],
        "queue_position": registration["queue_seq"],
        "position": registration["queue_seq"],
        "queue_place": registration["queue_seq"],
        "slot_number": registration["queue_seq"],
        "original_queue_position": registration["queue_seq"],
        "waiting_rank": waiting_ahead + 1 if registration["status"] == "waiting" else None,
        "positions_ahead": waiting_ahead,
        "registered_at": iso_us(registration["registered_at_us"]),
        "registered_at_us": registration["registered_at_us"],
        "updated_at": iso_us(registration["updated_at_us"]),
        "cancelled_at": iso_us(registration["cancelled_at_us"]),
        "expired_at": iso_us(registration["expired_at_us"]),
        "redeemed_at": iso_us(registration["redeemed_at_us"]),
        "pickup_points": accepted_with_flags or accepted_rows,
        "pickup_point_keys": [p["key"] for p in accepted_rows],
        "pickup_point_ids": accepted_ids,
        "point_keys": [p["key"] for p in accepted_rows],
        "location_keys": [p["key"] for p in accepted_rows],
        "accepted_pickup_points": accepted_rows,
        "accepted_pickup_point_ids": accepted_ids,
        "accepted_pickup_point_keys": [p["key"] for p in accepted_rows],
        "commitment": commitment_data,
        "promise": commitment_data,
        "commitment_id": commitment_data["commitment_id"] if commitment_data else None,
        "commitment_token": commitment_data["commitment_token"] if commitment_data else None,
        "promise_token": commitment_data["promise_token"] if commitment_data else None,
        "issued_at": commitment_data["issued_at"] if commitment_data else None,
        "expires_at": iso_us(expires_at_us),
        "expires_at_us": expires_at_us,
        "commitment_expires_at": iso_us(expires_at_us),
        "commitment_expires_at_us": expires_at_us,
        "deadline": iso_us(expires_at_us),
        "commitment_deadline": iso_us(expires_at_us),
        "promise_expires_at": iso_us(expires_at_us),
        "promise_deadline": iso_us(expires_at_us),
        "voucher": voucher,
        "redemption_voucher": voucher,
        "gift_voucher": voucher,
        "available_pickup_points": available,
        "selectable_pickup_points": available,
        "selectable_points": available,
        "pickup_point_options": available,
        "available_locations": available,
        "available_pickup_point_keys": [p["key"] for p in available],
        "available_pickup_point_ids": [p["id"] for p in available],
        "selectable_pickup_point_keys": [p["key"] for p in available],
        "selectable_pickup_point_ids": [p["id"] for p in available],
        "selectable_point_keys": [p["key"] for p in available],
        "available_location_keys": [p["key"] for p in available],
        "reused": reused,
        "idempotent_replay": reused,
        "server_time": iso_us(now_us),
        "server_time_us": now_us,
    }
    if voucher is not None:
        base["voucher_code"] = voucher["voucher_code"]
        base["redemption_code"] = voucher["redemption_code"]
        base["code"] = voucher["code"]
    return base


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def _visitor_has_redeemed(
    conn: sqlite3.Connection, campaign_id: int, visitor_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM gift_vouchers WHERE campaign_id = ? AND visitor_id = ?",
        (campaign_id, visitor_id),
    ).fetchone()


def _person_has_redeemed(
    conn: sqlite3.Connection, campaign_id: int, member_ids: Sequence[str]
) -> sqlite3.Row | None:
    """A voucher under any member id counts as the person's single redemption."""

    if not member_ids:
        return None
    placeholders = ",".join("?" for _ in member_ids)
    return conn.execute(
        f"SELECT * FROM gift_vouchers WHERE campaign_id = ?"
        f" AND visitor_id IN ({placeholders}) ORDER BY id LIMIT 1",
        (campaign_id, *member_ids),
    ).fetchone()


def _latest_person_registration(
    conn: sqlite3.Connection, campaign_id: int, member_ids: Sequence[str]
) -> sqlite3.Row | None:
    if not member_ids:
        return None
    placeholders = ",".join("?" for _ in member_ids)
    return conn.execute(
        f"SELECT * FROM gift_registrations WHERE campaign_id = ?"
        f" AND visitor_id IN ({placeholders}) ORDER BY id DESC LIMIT 1",
        (campaign_id, *member_ids),
    ).fetchone()


def _person_live_registrations(
    conn: sqlite3.Connection, campaign_id: int, member_ids: Sequence[str]
) -> list[sqlite3.Row]:
    if not member_ids:
        return []
    placeholders = ",".join("?" for _ in member_ids)
    return conn.execute(
        f"SELECT * FROM gift_registrations WHERE campaign_id = ?"
        f" AND visitor_id IN ({placeholders}) AND status IN ('waiting', 'promised')"
        f" ORDER BY id",
        (campaign_id, *member_ids),
    ).fetchall()


def _visitor_is_eligible(
    conn: sqlite3.Connection, campaign_id: int, member_ids: Sequence[str]
) -> dict[str, Any] | None:
    """Eligibility comes from a qualifying confirmed exposure of *any* member."""

    if not member_ids:
        return None
    placeholders = ",".join("?" for _ in member_ids)
    row = conn.execute(
        f"""
        SELECT e.key AS experiment_key, e.id AS experiment_id, x.variant AS variant
        FROM exposures x
        JOIN gift_eligible_versions gev
          ON gev.experiment_id = x.experiment_id AND gev.variant = x.variant
        JOIN experiments e ON e.id = x.experiment_id
        WHERE gev.campaign_id = ? AND x.visitor_id IN ({placeholders})
        ORDER BY x.id
        LIMIT 1
        """,
        (campaign_id, *member_ids),
    ).fetchone()
    if row is None:
        return None
    return {
        "experiment_key": row["experiment_key"],
        "experiment_id": row["experiment_id"],
        "variant": row["variant"],
        "version": row["variant"],
    }


def check_eligibility(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    now_us: int,
    campaign_key: str | None = None,
) -> dict[str, Any]:
    visitor_id = _clean_text(visitor_id, field="visitor_id")
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _prepare_campaign_state(conn, campaign, now_us)
        member_ids = identities.resolve_members(conn, visitor_id)
        placeholders = ",".join("?" for _ in member_ids)
        rows = conn.execute(
            f"""
            SELECT e.key AS experiment_key, x.visitor_id AS visitor_id,
                   x.variant AS variant,
                   x.confirmed_at_us AS confirmed_at_us
            FROM exposures x
            JOIN gift_eligible_versions gev
              ON gev.experiment_id = x.experiment_id AND gev.variant = x.variant
            JOIN experiments e ON e.id = x.experiment_id
            WHERE gev.campaign_id = ? AND x.visitor_id IN ({placeholders})
            ORDER BY x.id
            """,
            (campaign["id"], *member_ids),
        ).fetchall()
        matches = [
            {
                "experiment_key": row["experiment_key"],
                "visitor_id": row["visitor_id"],
                "variant": row["variant"],
                "version": row["variant"],
                "confirmed_at": iso_us(row["confirmed_at_us"]),
            }
            for row in rows
        ]
        return {
            "visitor_id": visitor_id,
            "identity": identities.identity_payload(conn, visitor_id),
            "campaign_key": campaign["key"],
            "eligible": bool(matches),
            "is_eligible": bool(matches),
            "eligible_versions": matches,
            "matches": matches,
            "server_time_us": now_us,
        }


def _resolve_point_ref(
    conn: sqlite3.Connection, campaign_id: int, ref: Any
) -> sqlite3.Row:
    text = _as_ref(ref)
    row = None
    if text.isdigit():
        row = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE campaign_id = ? AND id = ?",
            (campaign_id, int(text)),
        ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE campaign_id = ? AND key = ?",
            (campaign_id, text),
        ).fetchone()
    if row is None:
        raise GiftNotFound(f"pickup point {text!r} does not exist")
    return row


def _normalize_accepted_refs(
    conn: sqlite3.Connection, campaign_id: int, point_refs: Any
) -> list[int]:
    if point_refs is None:
        raise GiftValidationError("pickup_points must contain at least one point")
    if isinstance(point_refs, (str, int)):
        point_refs = [point_refs]
    if not isinstance(point_refs, Sequence) or isinstance(point_refs, (bytes, dict)):
        raise GiftValidationError("pickup_points must be a list")
    if len(point_refs) == 0:
        raise GiftValidationError("pickup_points must contain at least one point")
    if len(point_refs) > 200:
        raise GiftValidationError("a registration may accept at most 200 points")

    ids: list[int] = []
    seen: set[int] = set()
    for ref in point_refs:
        if isinstance(ref, dict):
            ref = _first(ref, "key", "pickup_point_key", "id", "pickup_point_id", "code")
        point = _resolve_point_ref(conn, campaign_id, ref)
        if int(point["id"]) not in seen:
            seen.add(int(point["id"]))
            ids.append(int(point["id"]))
    return ids


def _find_by_idempotency_key(
    conn: sqlite3.Connection, idempotency_key: str | None
) -> sqlite3.Row | None:
    if not idempotency_key:
        return None
    return conn.execute(
        "SELECT * FROM gift_registrations WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()


def register_visitor(
    conn: sqlite3.Connection,
    *,
    visitor_id: str,
    pickup_points: Any,
    now_us: int,
    campaign_key: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    visitor_id = _clean_text(visitor_id, field="visitor_id")
    if idempotency_key is not None:
        idempotency_key = _clean_text(
            idempotency_key, field="idempotency_key", max_length=200
        )

    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        campaign_id = int(campaign["id"])
        _expire_commitments(conn, campaign_id, now_us)

        # All member ids of the merged person share one registration/voucher.
        member_ids = identities.resolve_members(conn, visitor_id)

        idem = _find_by_idempotency_key(conn, idempotency_key)
        if idem is not None:
            if idem["visitor_id"] not in member_ids:
                raise Conflict(
                    "idempotency key was already used by another visitor",
                    code="idempotency_key_conflict",
                )
            _advance_queue(conn, campaign, now_us)
            idem = conn.execute(
                "SELECT * FROM gift_registrations WHERE id = ?", (idem["id"],)
            ).fetchone()
            return registration_payload(conn, idem, now_us=now_us, reused=True)

        accepted_ids = _normalize_accepted_refs(conn, campaign_id, pickup_points)
        accepted_json = json.dumps(accepted_ids)

        active_registrations = _person_live_registrations(
            conn, campaign_id, member_ids
        )
        if active_registrations:
            # The merge guarantees at most one surviving live registration per
            # person per campaign; keep returning it through any member id.
            active = active_registrations[-1]
            existing_ids = json.loads(active["accepted_point_ids_json"])
            if set(existing_ids) != set(accepted_ids):
                raise Conflict(
                    "visitor already has an active trial-gift registration",
                    code="active_registration_exists",
                    details={
                        "registration_id": active["id"],
                        "status": active["status"],
                        "accepted_pickup_point_ids": existing_ids,
                    },
                )
            if idempotency_key and not active["idempotency_key"]:
                conn.execute(
                    "UPDATE gift_registrations SET idempotency_key = ? WHERE id = ?",
                    (idempotency_key, active["id"]),
                )
            _advance_queue(conn, campaign, now_us)
            active = conn.execute(
                "SELECT * FROM gift_registrations WHERE id = ?", (active["id"],)
            ).fetchone()
            return registration_payload(conn, active, now_us=now_us, reused=True)

        redeemed = _person_has_redeemed(conn, campaign_id, member_ids)
        if redeemed is not None:
            raise Conflict(
                "visitor has already redeemed a trial-gift voucher",
                code="already_redeemed",
                details={"voucher_code": redeemed["code"]},
            )

        if campaign["status"] != "active":
            raise Conflict(
                "trial-gift campaign is not accepting registrations",
                code="gift_campaign_not_active",
                details={"status": campaign["status"]},
            )

        eligibility = _visitor_is_eligible(conn, campaign_id, member_ids)
        if eligibility is None:
            raise GiftNotEligible(
                "visitor does not have a confirmed exposure of an eligible experiment version"
            )

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(queue_seq), 0) + 1 AS next_seq FROM gift_registrations WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()
        next_seq = int(seq_row["next_seq"])
        cur = conn.execute(
            """
            INSERT INTO gift_registrations
                (campaign_id, visitor_id, queue_seq, accepted_point_ids_json,
                 status, idempotency_key, registered_at_us, updated_at_us)
            VALUES (?, ?, ?, ?, 'waiting', ?, ?, ?)
            """,
            (
                campaign_id,
                visitor_id,
                next_seq,
                accepted_json,
                idempotency_key,
                now_us,
                now_us,
            ),
        )
        registration_id = int(cur.lastrowid)
        _advance_queue(conn, campaign, now_us)
        registration = conn.execute(
            "SELECT * FROM gift_registrations WHERE id = ?", (registration_id,)
        ).fetchone()
        return registration_payload(conn, registration, now_us=now_us)


# ---------------------------------------------------------------------------
# Lookup for status/cancel/redeem
# ---------------------------------------------------------------------------


def _find_registration(
    conn: sqlite3.Connection,
    campaign: sqlite3.Row,
    *,
    visitor_id: str | None = None,
    registration_ref: Any = None,
    commitment_ref: Any = None,
    for_update: bool = False,
) -> sqlite3.Row:
    campaign_id = int(campaign["id"])
    reg = None
    commitment = None

    if commitment_ref is not None:
        ref = _as_ref(commitment_ref)
        if ref.isdigit():
            commitment = conn.execute(
                "SELECT * FROM gift_commitments WHERE campaign_id = ? AND id = ?",
                (campaign_id, int(ref)),
            ).fetchone()
        if commitment is None:
            commitment = conn.execute(
                "SELECT * FROM gift_commitments WHERE token = ?", (ref,)
            ).fetchone()
            if commitment is not None and int(commitment["campaign_id"]) != campaign_id:
                commitment = None
        if commitment is None:
            raise GiftCommitmentRejected(
                "trial-gift commitment was not found",
                code="commitment_not_found",
            )
        reg = conn.execute(
            "SELECT * FROM gift_registrations WHERE id = ?",
            (commitment["registration_id"],),
        ).fetchone()

    elif registration_ref is not None:
        ref = _as_ref(registration_ref)
        if ref in ("me", "current", "latest") and visitor_id is not None:
            reg = conn.execute(
                """
                SELECT * FROM gift_registrations
                WHERE campaign_id = ? AND visitor_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (campaign_id, visitor_id),
            ).fetchone()
            if reg is None:
                raise GiftNotFound("visitor has no trial-gift registration")
            return reg
        if ref.isdigit():
            reg = conn.execute(
                "SELECT * FROM gift_registrations WHERE campaign_id = ? AND id = ?",
                (campaign_id, int(ref)),
            ).fetchone()
        if reg is None:
            reg = conn.execute(
                "SELECT * FROM gift_registrations WHERE idempotency_key = ?", (ref,)
            ).fetchone()
            if reg is not None and int(reg["campaign_id"]) != campaign_id:
                reg = None
        if reg is None:
            raise GiftNotFound("trial-gift registration was not found")

    elif visitor_id is not None:
        visitor_id = _clean_text(visitor_id, field="visitor_id")
        member_ids = identities.resolve_members(conn, visitor_id)
        placeholders = ",".join("?" for _ in member_ids)
        # After a merge several member ids can each have a registration row.
        # Prefer the surviving live entry, then a redeemed one (its voucher
        # remains usable), and only then terminal cancelled/expired history.
        reg = conn.execute(
            f"""
            SELECT * FROM gift_registrations
            WHERE campaign_id = ? AND visitor_id IN ({placeholders})
            ORDER BY CASE status
                WHEN 'waiting' THEN 0
                WHEN 'promised' THEN 0
                WHEN 'redeemed' THEN 1
                ELSE 2
            END, id DESC
            LIMIT 1
            """,
            (campaign_id, *member_ids),
        ).fetchone()
        if reg is None:
            raise GiftNotFound("visitor has no trial-gift registration")
    else:
        raise GiftValidationError("visitor_id or registration_id is required")

    if reg is None:  # pragma: no cover - defensive
        raise GiftNotFound("trial-gift registration was not found")
    if visitor_id is not None:
        # A merged person may operate through a member id different from the
        # original registration's visitor id; both resolve to the same group.
        reg_members = identities.resolve_members(conn, reg["visitor_id"])
        if visitor_id not in reg_members:
            raise GiftCommitmentRejected(
                "registration does not belong to this visitor",
                code="registration_visitor_mismatch",
            )
    return reg


def get_registration_status(
    conn: sqlite3.Connection,
    *,
    now_us: int,
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    registration_ref: Any = None,
) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _prepare_campaign_state(conn, campaign, now_us)
        reg = _find_registration(
            conn,
            campaign,
            visitor_id=visitor_id,
            registration_ref=registration_ref,
        )
        return registration_payload(conn, reg, now_us=now_us)


def list_registrations(
    conn: sqlite3.Connection,
    *,
    now_us: int,
    campaign_key: str | None = None,
    status_filter: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _prepare_campaign_state(conn, campaign, now_us)
        sql = "SELECT * FROM gift_registrations WHERE campaign_id = ?"
        values: list[Any] = [campaign["id"]]
        if status_filter:
            sql += " AND status = ?"
            values.append(status_filter)
        sql += " ORDER BY queue_seq, id LIMIT ? OFFSET ?"
        values.extend([limit, offset])
        rows = conn.execute(sql, values).fetchall()
        return {
            "campaign_key": campaign["key"],
            "registrations": [
                registration_payload(conn, row, now_us=now_us) for row in rows
            ],
            "limit": limit,
            "offset": offset,
        }


def list_pickup_points(
    conn: sqlite3.Connection,
    *,
    now_us: int,
    campaign_key: str | None = None,
    visitor_id: str | None = None,
) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        _prepare_campaign_state(conn, campaign, now_us)
        rows = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE campaign_id = ? ORDER BY id",
            (campaign["id"],),
        ).fetchall()
        points = [_point_payload(conn, row) for row in rows]
        result: dict[str, Any] = {
            "campaign_key": campaign["key"],
            "pickup_points": points,
            "points": points,
            "locations": points,
            "server_time_us": now_us,
        }
        if visitor_id:
            member_ids = identities.resolve_members(conn, visitor_id.strip())
            placeholders = ",".join("?" for _ in member_ids)
            reg = conn.execute(
                f"""
                SELECT * FROM gift_registrations
                WHERE campaign_id = ? AND visitor_id IN ({placeholders})
                ORDER BY CASE status
                    WHEN 'waiting' THEN 0
                    WHEN 'promised' THEN 0
                    WHEN 'redeemed' THEN 1
                    ELSE 2
                END, id DESC
                LIMIT 1
                """,
                (campaign["id"], *member_ids),
            ).fetchone()
            if reg is not None:
                payload = registration_payload(conn, reg, now_us=now_us)
                result["registration"] = payload
                result["available_pickup_points"] = payload["available_pickup_points"]
        return result


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


def cancel_registration(
    conn: sqlite3.Connection,
    *,
    now_us: int,
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    registration_ref: Any = None,
    commitment_ref: Any = None,
) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        campaign_id = int(campaign["id"])
        _expire_commitments(conn, campaign_id, now_us)
        reg = _find_registration(
            conn,
            campaign,
            visitor_id=visitor_id,
            registration_ref=registration_ref,
            commitment_ref=commitment_ref,
        )

        if reg["status"] == "cancelled":
            _advance_queue(conn, campaign, now_us)
            reg = conn.execute(
                "SELECT * FROM gift_registrations WHERE id = ?", (reg["id"],)
            ).fetchone()
            return registration_payload(conn, reg, now_us=now_us, reused=True)

        if reg["status"] == "redeemed":
            member_ids = identities.resolve_members(conn, reg["visitor_id"])
            voucher = _person_has_redeemed(conn, campaign_id, member_ids)
            raise Conflict(
                "registration has already been redeemed",
                code="already_redeemed",
                details=(
                    {"voucher_code": voucher["code"]} if voucher is not None else None
                ),
            )

        if reg["status"] == "expired":
            raise GiftCommitmentRejected(
                "registration commitment has already expired",
                code="commitment_expired",
                details={"registration_id": reg["id"]},
            )

        if reg["status"] == "promised" and reg["current_commitment_id"] is not None:
            conn.execute(
                """
                UPDATE gift_commitments
                SET status = 'cancelled', cancelled_at_us = ?
                WHERE id = ? AND status = 'active'
                """,
                (now_us, reg["current_commitment_id"]),
            )

        conn.execute(
            """
            UPDATE gift_registrations
            SET status = 'cancelled', cancelled_at_us = ?, updated_at_us = ?
            WHERE id = ?
            """,
            (now_us, now_us, reg["id"]),
        )
        _advance_queue(conn, campaign, now_us)
        reg = conn.execute(
            "SELECT * FROM gift_registrations WHERE id = ?", (reg["id"],)
        ).fetchone()
        return registration_payload(conn, reg, now_us=now_us)


# ---------------------------------------------------------------------------
# Capacity administration
# ---------------------------------------------------------------------------


def update_pickup_point_capacity(
    conn: sqlite3.Connection,
    *,
    point_ref: Any,
    total_copies: Any = _UNSET,
    now_us: int,
    campaign_key: str | None = None,
    name: str | None = None,
) -> dict[str, Any]:
    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        campaign_id = int(campaign["id"])
        _expire_commitments(conn, campaign_id, now_us)
        point = _resolve_point_ref(conn, campaign_id, point_ref)
        if total_copies is _UNSET or total_copies is None:
            total_copies = int(point["total_copies"])
        total_copies = _non_negative_int(total_copies, field="total_copies")
        redeemed = _point_redeemed(conn, int(point["id"]))
        if total_copies < redeemed:
            raise Conflict(
                "capacity cannot be below copies already redeemed at this point",
                code="gift_capacity_below_redeemed",
                details={
                    "pickup_point_key": point["key"],
                    "total_copies": total_copies,
                    "redeemed_copies": redeemed,
                },
            )

        point_name = point["name"] if name is None else _clean_text(name, field="name")
        conn.execute(
            """
            UPDATE gift_pickup_points
            SET total_copies = ?, name = ?, updated_at_us = ?
            WHERE id = ?
            """,
            (total_copies, point_name, now_us, point["id"]),
        )

        feasible, details = _campaign_matching_state(conn, campaign_id)
        if not feasible:
            raise Conflict(
                "reducing this capacity would make a valid trial-gift promise impossible",
                code="gift_capacity_would_break_promises",
                details=details,
            )

        _advance_queue(conn, campaign, now_us)
        point = conn.execute(
            "SELECT * FROM gift_pickup_points WHERE id = ?", (point["id"],)
        ).fetchone()
        return {
            "campaign_key": campaign["key"],
            "pickup_point": _point_payload(conn, point),
            "server_time_us": now_us,
        }


def update_capacities(
    conn: sqlite3.Connection,
    *,
    capacities: Any,
    now_us: int,
    campaign_key: str | None = None,
) -> dict[str, Any]:
    if isinstance(capacities, dict):
        items = [{"point": key, "total_copies": value} for key, value in capacities.items()]
    elif isinstance(capacities, Sequence) and not isinstance(capacities, (str, bytes)):
        items = list(capacities)
    else:
        raise GiftValidationError("capacities must be a mapping or list")

    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        # Delegate each update in its own transaction is not possible while the
        # outer function owns one; call the internal path by recursion would
        # nest BEGIN.  Instead use upsert campaign's point handling.
        normalized: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                raise GiftValidationError("each capacity update must be an object")
            ref = _first(item, "point", "pickup_point", "point_ref", "key", "pickup_point_key", "id")
            cap = _first(item, "total_copies", "capacity", "quota", "value")
            normalized.append({"key": _as_ref(ref), "total_copies": cap})
        # Use a savepoint-like direct update then one feasibility check.
        campaign_id = int(campaign["id"])
        _expire_commitments(conn, campaign_id, now_us)
        for item in normalized:
            point = _resolve_point_ref(conn, campaign_id, item["key"])
            cap = _non_negative_int(item["total_copies"], field="total_copies")
            redeemed = _point_redeemed(conn, int(point["id"]))
            if cap < redeemed:
                raise Conflict(
                    "capacity cannot be below redeemed copies",
                    code="gift_capacity_below_redeemed",
                    details={"pickup_point_key": point["key"], "redeemed_copies": redeemed},
                )
            conn.execute(
                "UPDATE gift_pickup_points SET total_copies = ?, updated_at_us = ? WHERE id = ?",
                (cap, now_us, point["id"]),
            )
        feasible, details = _campaign_matching_state(conn, campaign_id)
        if not feasible:
            raise Conflict(
                "new capacities cannot cover all valid promises",
                code="gift_capacity_would_break_promises",
                details=details,
            )
        _advance_queue(conn, campaign, now_us)
        return campaign_payload(
            conn,
            conn.execute("SELECT * FROM gift_campaigns WHERE id = ?", (campaign_id,)).fetchone(),
        )


# ---------------------------------------------------------------------------
# Redemption
# ---------------------------------------------------------------------------


def redeem_gift(
    conn: sqlite3.Connection,
    *,
    now_us: int,
    visitor_id: str | None = None,
    campaign_key: str | None = None,
    registration_ref: Any = None,
    commitment_ref: Any = None,
    point_ref: Any = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if idempotency_key is not None:
        idempotency_key = _clean_text(
            idempotency_key, field="idempotency_key", max_length=200
        )

    with write_transaction(conn):
        campaign = _get_campaign(conn, campaign_key)
        campaign_id = int(campaign["id"])
        _expire_commitments(conn, campaign_id, now_us)

        # An idempotency key can identify a completed redemption even if the
        # caller does not repeat the commitment token.
        if idempotency_key:
            existing_by_key = conn.execute(
                "SELECT * FROM gift_vouchers WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing_by_key is not None:
                if visitor_id:
                    key_members = identities.resolve_members(conn, visitor_id)
                    if existing_by_key["visitor_id"] not in key_members:
                        raise Conflict(
                            "idempotency key was already used by another visitor",
                            code="idempotency_key_conflict",
                        )
                payload = _voucher_payload(conn, existing_by_key)
                payload.update(replayed=True, idempotent_replay=True)
                return _with_nested_voucher(payload)

        reg = _find_registration(
            conn,
            campaign,
            visitor_id=visitor_id,
            registration_ref=registration_ref,
            commitment_ref=commitment_ref,
        )
        # The registration keeps its original visitor id; the caller may use
        # any member id of the merged person to continue the same business.
        visitor_id = reg["visitor_id"]

        # One redemption per person per campaign, reachable through any member.
        person_voucher = _person_has_redeemed(
            conn, campaign_id, identities.resolve_members(conn, visitor_id)
        )
        if person_voucher is not None:
            payload = _voucher_payload(conn, person_voucher)
            payload.update(replayed=True, idempotent_replay=True)
            return _with_nested_voucher(payload)

        commitment = None
        if reg["current_commitment_id"] is not None:
            commitment = conn.execute(
                "SELECT * FROM gift_commitments WHERE id = ?",
                (reg["current_commitment_id"],),
            ).fetchone()

        # If a registration ref was supplied but its current commitment is not
        # usable, also allow an explicit token/id from the request to win.
        if commitment_ref is not None:
            ref = _as_ref(commitment_ref)
            explicit = None
            if ref.isdigit():
                explicit = conn.execute(
                    "SELECT * FROM gift_commitments WHERE campaign_id = ? AND id = ?",
                    (campaign_id, int(ref)),
                ).fetchone()
            if explicit is None:
                explicit = conn.execute(
                    "SELECT * FROM gift_commitments WHERE token = ?", (ref,)
                ).fetchone()
            if explicit is not None and int(explicit["registration_id"]) == int(reg["id"]):
                commitment = explicit

        if commitment is None:
            raise GiftCommitmentRejected(
                "registration has no pickup commitment",
                code="commitment_not_found",
            )

        existing_voucher = conn.execute(
            "SELECT * FROM gift_vouchers WHERE commitment_id = ?",
            (commitment["id"],),
        ).fetchone()
        if existing_voucher is not None:
            requested_point = None
            if point_ref is not None:
                requested_point = _resolve_point_ref(conn, campaign_id, point_ref)
            if (
                requested_point is not None
                and int(requested_point["id"]) != int(existing_voucher["pickup_point_id"])
            ):
                raise Conflict(
                    "commitment was already redeemed at another pickup point",
                    code="already_redeemed",
                    details={"voucher_code": existing_voucher["code"]},
                )
            if idempotency_key and not existing_voucher["idempotency_key"]:
                conn.execute(
                    "UPDATE gift_vouchers SET idempotency_key = ? WHERE id = ?",
                    (idempotency_key, existing_voucher["id"]),
                )
                existing_voucher = conn.execute(
                    "SELECT * FROM gift_vouchers WHERE id = ?",
                    (existing_voucher["id"],),
                ).fetchone()
            payload = _voucher_payload(conn, existing_voucher)
            payload.update({"replayed": True, "idempotent_replay": True})
            return _with_nested_voucher(payload)

        if commitment["status"] == "cancelled" or reg["status"] == "cancelled":
            raise GiftCommitmentRejected(
                "commitment was cancelled", code="commitment_cancelled"
            )
        if (
            commitment["status"] == "expired"
            or reg["status"] == "expired"
            or int(commitment["expires_at_us"]) <= now_us
        ):
            if commitment["status"] == "active":
                conn.execute(
                    "UPDATE gift_commitments SET status='expired', expired_at_us=? WHERE id=?",
                    (now_us, commitment["id"]),
                )
                conn.execute(
                    "UPDATE gift_registrations SET status='expired', expired_at_us=? WHERE id=?",
                    (now_us, reg["id"]),
                )
            raise GiftCommitmentRejected(
                "commitment has expired",
                code="commitment_expired",
                details={"expires_at": iso_us(commitment["expires_at_us"])},
            )

        if point_ref is None:
            raise GiftValidationError("pickup_point is required for redemption")
        point = _resolve_point_ref(conn, campaign_id, point_ref)
        accepted_ids = {int(x) for x in json.loads(reg["accepted_point_ids_json"])}
        if int(point["id"]) not in accepted_ids:
            raise GiftPointUnavailable(
                "visitor did not accept this pickup point when registering",
                code="pickup_point_not_accepted",
                details={
                    "pickup_point_key": point["key"],
                    "accepted_pickup_point_keys": registration_payload(
                        conn, reg, now_us=now_us
                    )["accepted_pickup_point_keys"],
                },
            )

        if not _choice_is_feasible(conn, campaign_id, int(commitment["id"]), int(point["id"])):
            available, _ = _available_point_payloads(conn, reg, commitment)
            raise GiftPointUnavailable(
                "choosing this point would prevent another currently valid promise from being fulfilled",
                details={
                    "pickup_point_key": point["key"],
                    "available_pickup_points": available,
                    "available_pickup_point_keys": [item["key"] for item in available],
                },
            )

        # Database unique(campaign_id, visitor_id) is the final one-voucher
        # guarantee even if a caller somehow presents another commitment.
        code = "GIFT-" + secrets.token_urlsafe(18).replace("_", "-")
        cur = conn.execute(
            """
            INSERT INTO gift_vouchers
                (campaign_id, commitment_id, registration_id, visitor_id, code,
                 pickup_point_id, idempotency_key, redeemed_at_us)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                commitment["id"],
                reg["id"],
                visitor_id,
                code,
                point["id"],
                idempotency_key,
                now_us,
            ),
        )
        conn.execute(
            """
            UPDATE gift_commitments
            SET status = 'redeemed', redeemed_at_us = ?
            WHERE id = ?
            """,
            (now_us, commitment["id"]),
        )
        conn.execute(
            """
            UPDATE gift_registrations
            SET status = 'redeemed', redeemed_at_us = ?, updated_at_us = ?
            WHERE id = ?
            """,
            (now_us, now_us, reg["id"]),
        )

        # Redemption fixes one flexible promise to one point.  This can free
        # flexibility elsewhere, so process any waiters that are now addable.
        _advance_queue(conn, campaign, now_us)

        voucher = conn.execute(
            "SELECT * FROM gift_vouchers WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        payload = _voucher_payload(conn, voucher)
        payload.update({"replayed": False, "idempotent_replay": False})
        return _with_nested_voucher(payload)


# ---------------------------------------------------------------------------
# Identity merge folding
# ---------------------------------------------------------------------------


def _cancel_live_registration(
    conn: sqlite3.Connection,
    registration: sqlite3.Row,
    now_us: int,
) -> None:
    """Cancel one surviving-but-rejected registration and its active promise.

    Revoked promises can never be honoured; their registration becomes
    terminal so it releases any queue share under the normal queue rules.
    Expired promises never participate in the keep/drop choice because they
    are already terminal.
    """

    if registration["current_commitment_id"] is not None:
        conn.execute(
            """
            UPDATE gift_commitments
            SET status = 'cancelled', cancelled_at_us = ?
            WHERE id = ? AND status = 'active'
            """,
            (now_us, registration["current_commitment_id"]),
        )
    conn.execute(
        """
        UPDATE gift_registrations
        SET status = 'cancelled', cancelled_at_us = ?, updated_at_us = ?
        WHERE id = ? AND status IN ('waiting', 'promised')
        """,
        (now_us, now_us, registration["id"]),
    )


def _live_registration_rank(row: sqlite3.Row) -> tuple[int, int]:
    """Promises beat waiting entries; within a kind the earlier queue wins."""

    kind = 0 if row["status"] == "promised" else 1
    return (kind, int(row["queue_seq"]))


def merge_gift_state(
    conn: sqlite3.Connection,
    *,
    source_group_id: int,
    target_group_id: int,
    source_members: Sequence[str],
    target_members: Sequence[str],
    now_us: int,
) -> dict[str, Any]:
    """Fold trial-gift state for an identity merge, per affected campaign.

    Rules (applied independently for every campaign touched by either group):

    * both groups already redeemed the campaign -> the whole merge is
      rejected and nothing on either side changes;
    * one side redeemed -> its voucher is kept untouched and every surviving
      live registration/promise of the merged person is cancelled;
    * neither redeemed -> at most one live registration survives: an active
      promise outranks a waiting entry, and within the same kind the entry
      with the earlier queue position wins.  The winner keeps its queue slot,
      accepted pickup points and promise deadline; losers are cancelled.
    Expired promises do not take part.  After the cancellations each affected
    campaign's queue advances under its normal rules, so the released share
    is reused by the next waiters.
    """

    all_members = sorted(set(source_members) | set(target_members))
    if not all_members:
        return {"campaigns": []}
    placeholders = ",".join("?" for _ in all_members)
    member_bindings = tuple(all_members)

    # Only campaigns actually touched by these visitors are inspected; other
    # visitors and unrelated campaigns are never scanned.
    campaign_rows = conn.execute(
        f"""
        SELECT DISTINCT c.* FROM gift_campaigns c
        WHERE c.id IN (
            SELECT campaign_id FROM gift_registrations
            WHERE visitor_id IN ({placeholders})
            UNION
            SELECT campaign_id FROM gift_vouchers
            WHERE visitor_id IN ({placeholders})
            UNION
            SELECT campaign_id FROM gift_commitments
            WHERE visitor_id IN ({placeholders})
        ) ORDER BY c.id
        """,
        member_bindings + member_bindings + member_bindings,
    ).fetchall()

    summaries: list[dict[str, Any]] = []
    for campaign in campaign_rows:
        campaign_id = int(campaign["id"])
        # Lazy expiry is member-scoped so unrelated visitors are never touched.
        _expire_commitments(conn, campaign_id, now_us)

        source_voucher = _person_has_redeemed(conn, campaign_id, source_members)
        target_voucher = _person_has_redeemed(conn, campaign_id, target_members)
        if source_voucher is not None and target_voucher is not None:
            raise Conflict(
                "identity merge rejected: both visitors have already redeemed"
                " the same trial-gift campaign",
                code="gift_merge_already_redeemed",
                details={
                    "campaign_key": campaign["key"],
                    "source_voucher_code": source_voucher["code"],
                    "keep_voucher_code": target_voucher["code"],
                },
            )

        live = _person_live_registrations(conn, campaign_id, all_members)
        cancelled_ids: list[int] = []
        kept_id: int | None = None
        kept_voucher_code: str | None = None

        if source_voucher is not None or target_voucher is not None:
            # The existing voucher stays exactly as it is; no second copy may
            # exist for the merged person, so every live entry is cancelled.
            voucher = target_voucher or source_voucher
            kept_voucher_code = voucher["code"]
            for registration in live:
                _cancel_live_registration(conn, registration, now_us)
                cancelled_ids.append(int(registration["id"]))
        elif live:
            # No redemption: keep the single highest-ranked live entry.
            winner = min(live, key=_live_registration_rank)
            kept_id = int(winner["id"])
            for registration in live:
                if int(registration["id"]) == kept_id:
                    continue
                _cancel_live_registration(conn, registration, now_us)
                cancelled_ids.append(int(registration["id"]))

        # The affected campaign advances its own queue normally; released
        # shares become available to later waiters.
        refreshed_campaign = conn.execute(
            "SELECT * FROM gift_campaigns WHERE id = ?", (campaign_id,)
        ).fetchone()
        _advance_queue(conn, refreshed_campaign, now_us)

        summaries.append(
            {
                "campaign_key": campaign["key"],
                "campaign_id": campaign_id,
                "kept_registration_id": kept_id,
                "kept_voucher_code": kept_voucher_code,
                "cancelled_registration_ids": cancelled_ids,
                "cancelled_count": len(cancelled_ids),
            }
        )

    return {"campaigns": summaries}


# Friendly aliases for callers/tests that use the domain language directly.
create_campaign = upsert_campaign
configure_campaign = upsert_campaign
create_trial_gift_campaign = upsert_campaign
configure_trial_gift = upsert_campaign
signup = register_visitor
register_for_gift = register_visitor
register_gift = register_visitor
get_status = get_registration_status
get_gift_status = get_registration_status
cancel_gift = cancel_registration
cancel_gift_registration = cancel_registration
redeem = redeem_gift
redeem_trial_gift = redeem_gift
update_point_capacity = update_pickup_point_capacity
