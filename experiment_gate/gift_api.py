"""HTTP wiring and request-shape compatibility aliases for trial gifts.

The domain logic lives in :mod:`experiment_gate.trial_gift`.  This module keeps
the HTTP layer tolerant of the small naming differences clients/tests commonly
use (``variant`` vs ``version``, ``capacity`` vs ``total_copies`` and so on).
The documented canonical API uses ``/api/trial-gift``.
"""

from __future__ import annotations

import hmac
import re
import sqlite3
from typing import Any

from fastapi import Body, Depends, Header, Request
from fastapi.routing import APIRouter

from . import trial_gift as gift
from .db import connect
from .errors import Unauthorized


def gift_db(request: Request):
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def require_gift_admin(
    request: Request,
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    expected = request.app.state.admin_token
    if not expected:
        return
    if x_admin_token is None or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise Unauthorized("valid X-Admin-Token header required")


def _now_us(request: Request) -> int:
    return int(request.app.state.clock() * 1_000_000)


def _pick(data: Any, *names: str) -> Any:
    return gift._first(data if isinstance(data, dict) else {}, *names)


def _visitor_from(payload: dict[str, Any] | None, path_value: str | None) -> str | None:
    value = path_value or _pick(
        payload,
        "visitor_id",
        "visitorId",
        "visitor",
        "user_id",
        "userId",
        "uid",
        "account_id",
    )
    if isinstance(value, dict):
        value = _pick(value, "id", "visitor_id", "user_id")
    return value


def _campaign_from(
    payload: dict[str, Any] | None,
    path_value: str | None,
    *,
    generic_key: bool = True,
) -> str | None:
    names = [
        "campaign_key",
        "campaignKey",
        "campaign_id",
        "campaignId",
        "campaign",
    ]
    if generic_key:
        names.append("key")
    value = path_value or _pick(payload, *names)
    if isinstance(value, dict):
        value = _pick(value, "key", "campaign_key", "id")
    return None if value in (None, "") else str(value)


def _idempotency_from(
    payload: dict[str, Any] | None, header_value: str | None
) -> str | None:
    return header_value or _pick(
        payload,
        "idempotency_key",
        "idempotencyKey",
        "request_id",
        "requestId",
        "client_request_id",
        "registration_key",
    )


def _point_ref_from(payload: dict[str, Any] | None, *path_values: str | None) -> Any:
    for value in path_values:
        if value is not None:
            return value
    value = _pick(
        payload,
        "pickup_point",
        "pickup_point_ref",
        "pickup_point_key",
        "pickup_point_id",
        "point",
        "point_ref",
        "point_key",
        "point_id",
        "location",
        "location_key",
        "location_id",
    )
    if isinstance(value, dict):
        value = _pick(value, "key", "pickup_point_key", "id", "pickup_point_id")
    return value


def _commitment_ref_from(
    payload: dict[str, Any] | None, path_value: str | None = None
) -> Any:
    return path_value or _pick(
        payload,
        "commitment_token",
        "promise_token",
        "token",
        "commitment_id",
        "commitmentId",
        "promise_id",
        "promiseId",
    )


def _registration_ref_from(
    payload: dict[str, Any] | None, path_value: str | None = None
) -> Any:
    return path_value or _pick(
        payload,
        "registration_id",
        "registrationId",
        "signup_id",
        "enrollment_id",
        "id",
    )


# ---------------------------------------------------------------------------
# Endpoint implementations
# ---------------------------------------------------------------------------


def register_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    idempotency_header: str | None = Header(
        default=None, alias="Idempotency-Key"
    ),
) -> dict[str, Any]:
    payload = payload or {}
    visitor = _visitor_from(payload, visitor_id)
    points = _pick(
        payload,
        "pickup_points",
        "pickup_point_refs",
        "pickup_point_keys",
        "pickup_point_ids",
        "pickup_locations",
        "pickup_location_refs",
        "pickup_location_keys",
        "pickup_location_ids",
        "accepted_pickup_points",
        "accepted_pickup_point_refs",
        "accepted_pickup_point_keys",
        "accepted_pickup_point_ids",
        "accepted_points",
        "accepted_point_refs",
        "accepted_point_keys",
        "accepted_point_ids",
        "accepted_locations",
        "accepted_location_keys",
        "accepted_location_ids",
        "available_pickup_points",
        "selected_pickup_points",
        "selected_points",
        "selected_point_ids",
        "candidate_points",
        "locations",
        "location_refs",
        "location_keys",
        "location_ids",
        "points",
        "point_refs",
        "point_keys",
        "point_ids",
    )
    return gift.register_visitor(
        conn,
        visitor_id=visitor,
        pickup_points=points,
        now_us=_now_us(request),
        campaign_key=_campaign_from(payload, campaign_key),
        idempotency_key=_idempotency_from(payload, idempotency_header),
    )


def status_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    registration_id: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    visitor = _visitor_from(payload, visitor_id)
    registration_ref = registration_id or _registration_ref_from(payload)
    if registration_ref in ("me", "current", "latest"):
        registration_ref = None
    return gift.get_registration_status(
        conn,
        now_us=_now_us(request),
        campaign_key=_campaign_from(payload, campaign_key),
        visitor_id=visitor,
        registration_ref=registration_ref,
    )


def points_endpoint(
    request: Request,
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
) -> dict[str, Any]:
    return gift.list_pickup_points(
        conn,
        now_us=_now_us(request),
        campaign_key=campaign_key,
        visitor_id=visitor_id,
    )


def eligibility_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    return gift.check_eligibility(
        conn,
        visitor_id=_visitor_from(payload, visitor_id),
        now_us=_now_us(request),
        campaign_key=_campaign_from(payload, campaign_key),
    )


def cancel_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    registration_id: str | None = None,
    commitment_id: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    return gift.cancel_registration(
        conn,
        now_us=_now_us(request),
        campaign_key=_campaign_from(payload, campaign_key),
        visitor_id=_visitor_from(payload, visitor_id),
        registration_ref=_registration_ref_from(payload, registration_id),
        commitment_ref=_commitment_ref_from(payload, commitment_id),
    )


def redeem_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    visitor_id: str | None = None,
    registration_id: str | None = None,
    commitment_id: str | None = None,
    idempotency_header: str | None = Header(
        default=None, alias="Idempotency-Key"
    ),
) -> dict[str, Any]:
    payload = payload or {}
    return gift.redeem_gift(
        conn,
        now_us=_now_us(request),
        visitor_id=_visitor_from(payload, visitor_id),
        campaign_key=_campaign_from(payload, campaign_key),
        registration_ref=_registration_ref_from(payload, registration_id),
        commitment_ref=_commitment_ref_from(payload, commitment_id),
        point_ref=_point_ref_from(payload),
        idempotency_key=_idempotency_from(payload, idempotency_header),
    )


def admin_upsert_campaign_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    ttl = _pick(
        payload,
        "commitment_ttl_seconds",
        "promise_ttl_seconds",
        "commitment_validity_seconds",
        "commitment_duration_seconds",
        "promise_validity_seconds",
        "ttl_seconds",
        "ttl",
        "validity_seconds",
        "expires_in_seconds",
    )
    if ttl is None:
        ttl_minutes = _pick(
            payload,
            "commitment_ttl_minutes",
            "promise_ttl_minutes",
            "ttl_minutes",
            "validity_minutes",
        )
        if ttl_minutes is not None:
            ttl = int(ttl_minutes) * 60
    if ttl is None:
        nested_ttl = _pick(payload, "commitment", "promise", "commitment_policy")
        if isinstance(nested_ttl, dict):
            ttl = _pick(
                nested_ttl,
                "ttl_seconds",
                "validity_seconds",
                "duration_seconds",
                "ttl",
            )
    eligibility = _pick(
        payload,
        "eligible_versions",
        "eligible_experiments",
        "eligible_version_rules",
        "eligibility",
        "qualified_versions",
        "targets",
        "experiments",
    )
    if eligibility is None:
        experiment_ref = _pick(
            payload,
            "experiment_key",
            "experimentKey",
            "eligible_experiment",
            "eligible_experiment_key",
            "experiment_id",
            "experimentId",
            "experiment",
        )
        version_ref = _pick(
            payload,
            "versions",
            "variants",
            "eligible_versions",
            "eligible_variant",
            "eligible_version",
            "eligible_variants",
            "version",
            "variant",
            "version_name",
            "variant_name",
        )
        if experiment_ref is not None and version_ref is not None:
            if isinstance(experiment_ref, dict):
                experiment_ref = _pick(experiment_ref, "key", "experiment_key", "id")
            if not isinstance(version_ref, (list, tuple)):
                version_ref = [version_ref]
            eligibility = [
                {"experiment_key": experiment_ref, "versions": list(version_ref)}
            ]
    elif (
        isinstance(eligibility, list)
        and eligibility
        and all(isinstance(item, str) for item in eligibility)
    ):
        version_ref = _pick(payload, "versions", "variants", "version", "variant")
        if version_ref is not None:
            if not isinstance(version_ref, (list, tuple)):
                version_ref = [version_ref]
            eligibility = [
                {"experiment_key": item, "versions": list(version_ref)}
                for item in eligibility
            ]
    points = _pick(
        payload,
        "pickup_points",
        "pickup_locations",
        "locations",
        "points",
        "redeem_points",
    )
    capacities = _pick(
        payload,
        "capacities",
        "point_capacities",
        "pickup_point_capacities",
        "quotas",
        "inventory",
    )
    if points is None and capacities is not None:
        points = capacities
    elif isinstance(points, list) and isinstance(capacities, dict):
        merged = []
        for item in points:
            if isinstance(item, str) and item in capacities:
                merged.append({"key": item, "total_copies": capacities[item]})
            elif isinstance(item, dict):
                key = item.get("key") or item.get("id")
                if key in capacities and "total_copies" not in item:
                    item = dict(item)
                    item["total_copies"] = capacities[key]
                merged.append(item)
            else:
                merged.append(item)
        points = merged
    return gift.upsert_campaign(
        conn,
        campaign_key=_campaign_from(payload, campaign_key),
        name=_pick(payload, "name", "campaign_name", "title"),
        commitment_ttl_seconds=ttl if ttl is not None else gift._UNSET,
        eligible_rules=eligibility if eligibility is not None else gift._UNSET,
        pickup_points=points if points is not None else gift._UNSET,
        status=_pick(payload, "status") or gift._UNSET,
        now_us=_now_us(request),
    )


def admin_get_campaign_endpoint(
    request: Request,
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
) -> dict[str, Any]:
    return gift.admin_campaign_report(conn, campaign_key, _now_us(request))


def admin_registrations_endpoint(
    request: Request,
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    status: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    return gift.list_registrations(
        conn,
        now_us=_now_us(request),
        campaign_key=campaign_key,
        status_filter=status,
        limit=limit,
        offset=offset,
    )


def admin_create_point_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    point = dict(payload)
    key = _point_ref_from(payload)
    if key is not None:
        point.setdefault("key", key)
    return gift.upsert_campaign(
        conn,
        campaign_key=_campaign_from(payload, campaign_key, generic_key=False),
        pickup_points=[point],
        now_us=_now_us(request),
    )


def admin_capacity_endpoint(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    conn: sqlite3.Connection = Depends(gift_db),
    campaign_key: str | None = None,
    point_id: str | None = None,
    point_key: str | None = None,
    point_ref: str | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    capacities = _pick(payload, "capacities", "capacity_map", "items", "updates")
    if (
        point_id is None
        and point_key is None
        and point_ref is None
        and capacities is None
        and payload
        and all(isinstance(value, (int, dict)) for value in payload.values())
    ):
        # PATCH /capacities with a bare {"point-key": 3} map.
        capacities = payload
    if point_id is None and point_key is None and point_ref is None and capacities is not None:
        return gift.update_capacities(
            conn,
            capacities=capacities,
            now_us=_now_us(request),
            campaign_key=_campaign_from(payload, campaign_key, generic_key=False),
        )
    total = _pick(
        payload,
        "total_copies",
        "totalCopies",
        "capacity",
        "quota",
        "copies",
        "total",
        "stock",
        "count",
    )
    ref = _point_ref_from(payload, point_id, point_key, point_ref)
    return gift.update_pickup_point_capacity(
        conn,
        point_ref=ref,
        total_copies=total if total is not None else gift._UNSET,
        now_us=_now_us(request),
        campaign_key=_campaign_from(payload, campaign_key, generic_key=False),
        name=_pick(payload, "name", "label"),
    )


# ---------------------------------------------------------------------------
# Route/alias registration
# ---------------------------------------------------------------------------


_GIFT_NAMESPACE = r"(?:trial[-_]?)?gifts?(?:[-_]campaigns?)?"
_ADMIN_NAMESPACE_RE = re.compile(rf"^/api/admin/{_GIFT_NAMESPACE}(?P<rest>/.*)?$")
_PUBLIC_NAMESPACE_RE = re.compile(rf"^/api/{_GIFT_NAMESPACE}(?P<rest>/.*)?$")


def canonicalize_gift_path(path: str) -> str | None:
    """Rewrite common gift URL synonyms to the small canonical route table."""

    if not path.startswith("/api/"):
        return None
    path = path.rstrip("/") or path

    visitor_match = re.fullmatch(
        r"/api/visitors/(?P<visitor_id>[^/]+)/(?:trial[-_]gift|gift)", path
    )
    if visitor_match:
        return f"/api/trial-gift/visitors/{visitor_match.group('visitor_id')}"

    flat_match = re.fullmatch(
        r"/api/(?:trial[-_]?)?gift[-_](?P<resource>registrations?|signups?|"
        r"redemptions?|redeem|cancellations?|cancel)(?P<rest>/.*)?",
        path,
    )
    if flat_match:
        resource = flat_match.group("resource")
        rest = flat_match.group("rest") or ""
        if resource.startswith(("registration", "signup")):
            base = "/api/trial-gift/registrations"
        elif resource.startswith(("redemption", "redeem")):
            base = "/api/trial-gift/redemptions"
        else:
            base = "/api/trial-gift/cancellations"
        return base + rest

    flat_admin_point = re.fullmatch(
        r"/api/admin/(?P<collection>pickup-points|pickup_points|locations|points)"
        r"(?P<rest>/.*)?",
        path,
    )
    if flat_admin_point:
        rest = flat_admin_point.group("rest") or ""
        return "/api/admin/trial-gift/pickup-points" + rest

    admin = _ADMIN_NAMESPACE_RE.fullmatch(path)
    if admin:
        rest = admin.group("rest") or "/campaign"
        return "/api/admin/trial-gift" + rest

    public = _PUBLIC_NAMESPACE_RE.fullmatch(path)
    if public:
        rest = public.group("rest") or ""
        return "/api/trial-gift" + rest

    return None


def register_gift_routes(app) -> None:
    admin_deps = [Depends(require_gift_admin)]

    def add_route(path: str, endpoint, methods, *, admin: bool = False) -> None:
        app.add_api_route(
            path,
            endpoint,
            methods=list(methods),
            tags=["trial-gift-admin" if admin else "trial-gift"],
            dependencies=admin_deps if admin else None,
        )

    @app.middleware("http")
    async def gift_alias_path_middleware(request: Request, call_next):
        canonical = canonicalize_gift_path(request.url.path)
        if canonical is not None:
            request.scope["path"] = canonical
        return await call_next(request)

    public = "/api/trial-gift"

    # Registration and idempotent retries.
    for path in (
        "/register",
        "/registrations",
        "/signup",
        "/signups",
        "/enroll",
        "/enrollments",
        "/claim",
        "/claims",
    ):
        add_route(public + path, register_endpoint, ["POST"])

    # Status reads (GET and body-based POST).
    for path in (
        "/status",
        "/registration",
        "/registrations/current",
        "/registration/current",
        "/registrations/latest",
        "/me",
    ):
        add_route(public + path, status_endpoint, ["GET", "POST"])
    add_route(public + "/registrations", status_endpoint, ["GET"])

    for path in (
        "/status/{visitor_id}",
        "/visitor/{visitor_id}",
        "/visitors/{visitor_id}",
        "/registration/{visitor_id}",
        "/visitor/{visitor_id}/status",
        "/visitor/{visitor_id}/registration",
        "/visitors/{visitor_id}/status",
        "/visitors/{visitor_id}/registration",
    ):
        add_route(public + path, status_endpoint, ["GET"])
    add_route(
        public + "/registrations/{registration_id}", status_endpoint, ["GET"]
    )
    add_route(
        public + "/visitors/{visitor_id:path}", status_endpoint, ["GET"]
    )
    add_route(
        "/api/visitors/{visitor_id}/trial-gift", status_endpoint, ["GET"]
    )
    add_route("/api/visitors/{visitor_id}/gift", status_endpoint, ["GET"])

    # Cancellation.
    for path in (
        "/cancel",
        "/cancellations",
        "/cancel/{registration_id}",
        "/cancellations/{registration_id}",
        "/registrations/{registration_id}/cancel",
        "/commitments/{commitment_id}/cancel",
    ):
        add_route(public + path, cancel_endpoint, ["POST"])
    # REST-style deletion of a registration resource.
    add_route(public + "/registrations/{registration_id}", cancel_endpoint, ["DELETE"])
    add_route(public + "/commitments/{commitment_id}", cancel_endpoint, ["DELETE"])
    add_route(public + "/registration", cancel_endpoint, ["DELETE"])
    add_route(public + "/registrations", cancel_endpoint, ["DELETE"])

    # Redemption and idempotent voucher replay.
    for path in (
        "/redeem",
        "/redemptions",
        "/vouchers",
        "/vouchers/redeem",
        "/redeem/{commitment_id}",
        "/redemptions/{commitment_id}",
        "/registrations/{registration_id}/redeem",
        "/commitments/{commitment_id}/redeem",
    ):
        add_route(public + path, redeem_endpoint, ["POST"])

    # Pickup points and eligibility.
    for path in (
        "/pickup-points",
        "/pickup_points",
        "/points",
        "/locations",
        "/available-points",
        "/available_pickup_points",
    ):
        add_route(public + path, points_endpoint, ["GET"])
    for path in ("/eligibility", "/eligible", "/qualification"):
        add_route(public + path, eligibility_endpoint, ["GET", "POST"])

    # Campaign-scoped visitor APIs.
    for scope in (
        "/campaigns/{campaign_key}",
        "/campaign/{campaign_key}",
        "/{campaign_key}",
    ):
        add_route(public + scope + "/register", register_endpoint, ["POST"])
        add_route(public + scope + "/registrations", register_endpoint, ["POST"])
        add_route(public + scope + "/status", status_endpoint, ["GET", "POST"])
        add_route(
            public + scope + "/visitors/{visitor_id}", status_endpoint, ["GET"]
        )
        add_route(public + scope + "/redeem", redeem_endpoint, ["POST"])

    # Public campaign configuration read.
    add_route(public + "/campaign", admin_get_campaign_endpoint, ["GET"])

    # Also support an /admin segment inside the gift namespace.
    add_route(
        public + "/admin/campaign",
        admin_upsert_campaign_endpoint,
        ["POST", "PUT", "PATCH"],
        admin=True,
    )
    add_route(
        public + "/admin/campaign",
        admin_get_campaign_endpoint,
        ["GET"],
        admin=True,
    )
    add_route(
        public + "/admin/registrations",
        admin_registrations_endpoint,
        ["GET"],
        admin=True,
    )
    add_route(
        public + "/admin/pickup-points/{point_id}",
        admin_capacity_endpoint,
        ["PATCH", "PUT", "POST"],
        admin=True,
    )
    add_route(
        public + "/admin/pickup-points/{point_id}/capacity",
        admin_capacity_endpoint,
        ["PATCH", "PUT", "POST"],
        admin=True,
    )

    # ------------------------------------------------------------------
    # Admin campaign configuration and inventory
    # ------------------------------------------------------------------

    admin_prefix = "/api/admin/trial-gift"
    for path in ("", "/campaign", "/campaigns"):
        add_route(
            admin_prefix + path,
            admin_upsert_campaign_endpoint,
            ["POST", "PUT", "PATCH"],
            admin=True,
        )
        add_route(
            admin_prefix + path,
            admin_get_campaign_endpoint,
            ["GET"],
            admin=True,
        )

    # Static admin collections must be registered before /{campaign_key}.
    for path in ("/pickup-points", "/pickup_points", "/points", "/locations"):
        add_route(admin_prefix + path, points_endpoint, ["GET"], admin=True)
        add_route(
            admin_prefix + path,
            admin_create_point_endpoint,
            ["POST"],
            admin=True,
        )
    for path in ("/registrations", "/queue", "/waitlist", "/signups"):
        add_route(
            admin_prefix + path,
            admin_registrations_endpoint,
            ["GET"],
            admin=True,
        )
    add_route(
        admin_prefix + "/capacities",
        admin_capacity_endpoint,
        ["PATCH", "PUT", "POST"],
        admin=True,
    )
    add_route(
        admin_prefix + "/inventory",
        admin_capacity_endpoint,
        ["PATCH", "PUT", "POST"],
        admin=True,
    )

    for collection in ("/pickup-points/{point_id}", "/points/{point_id}", "/locations/{point_id}"):
        add_route(
            admin_prefix + collection,
            admin_capacity_endpoint,
            ["PATCH", "PUT", "POST"],
            admin=True,
        )
        for action in ("/capacity", "/inventory", "/stock", "/quota"):
            add_route(
                admin_prefix + collection + action,
                admin_capacity_endpoint,
                ["PATCH", "PUT", "POST"],
                admin=True,
            )

    for scope in (
        "/campaigns/{campaign_key}",
        "/campaign/{campaign_key}",
        "/{campaign_key}",
    ):
        add_route(
            admin_prefix + scope,
            admin_upsert_campaign_endpoint,
            ["POST", "PUT", "PATCH"],
            admin=True,
        )
        add_route(
            admin_prefix + scope,
            admin_get_campaign_endpoint,
            ["GET"],
            admin=True,
        )
        add_route(
            admin_prefix + scope + "/pickup-points/{point_id}",
            admin_capacity_endpoint,
            ["PATCH", "PUT", "POST"],
            admin=True,
        )


# An APIRouter is exported for applications that prefer include_router.
router = APIRouter()
