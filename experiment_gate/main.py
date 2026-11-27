"""FastAPI application for the experiment gate.

Endpoints
---------
Visitor facing (frontend must treat any non-2xx as "show the ordinary page"):

* ``POST /api/experiments/{key}/claim``   -> reserve variant + time-boxed permit
* ``POST /api/confirm``                   -> confirm the actual exposure (required
                                            before anything is rendered)
* ``GET  /api/visitors/{visitor_id}``     -> reservations vs confirmed exposures

Admin:

* ``GET/POST /api/admin/experiments``
* ``PATCH    /api/admin/experiments/{key}``  (name and mutually-exclusive tags only)
* ``POST     /api/admin/experiments/{key}/pause``
* ``POST     /api/admin/experiments/{key}/resume``
* ``GET      /api/admin/experiments/{key}/reservations``
* ``GET      /api/admin/experiments/{key}/exposures``
* ``GET      /api/admin/round``
"""

from __future__ import annotations

import hmac
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import identities, service, trial_gift
from .db import connect, init_db
from .errors import ApiError, NotFound, Unauthorized
from .gift_api import register_gift_routes
from .models import ClaimRequest, ConfirmRequest, ExperimentCreate, ExperimentUpdate, IdentityMergeRequest
from .service import _UNSET

DEFAULT_DB_PATH = os.environ.get(
    "EXPERIMENT_GATE_DB",
    str(Path(__file__).resolve().parent.parent / "experiment_gate.db"),
)
ADMIN_TOKEN_ENV = "EXPERIMENT_GATE_ADMIN_TOKEN"


def _now_us(clock: Callable[[], float]) -> int:
    return int(clock() * 1_000_000)


def create_app(
    db_path: str | None = None,
    *,
    clock: Callable[[], float] = time.time,
    admin_token: str | None = None,
    default_ttl_seconds: int = service.DEFAULT_TTL_SECONDS,
    init: bool = True,
) -> FastAPI:
    resolved_db = db_path or DEFAULT_DB_PATH
    # An explicitly passed token wins; otherwise fall back to the environment.
    # A token of "" disables admin authentication (intended for local dev only).
    resolved_admin_token = (
        admin_token if admin_token is not None else os.environ.get(ADMIN_TOKEN_ENV)
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        # Idempotent: safe for the worker and for repeated TestClient startups.
        init_db(
            application.state.db_path,
            started_at_us=_now_us(application.state.clock),
        )
        yield

    if init:
        init_db(resolved_db, started_at_us=_now_us(clock))

    app = FastAPI(
        title="Experiment Gate",
        version="1.0.0",
        lifespan=lifespan,
        description=(
            "Stable per-round variant assignment with mutually exclusive "
            "experiment permits and confirmed exposures. No behavioural "
            "analytics are collected."
        ),
    )
    app.state.db_path = resolved_db
    app.state.clock = clock
    app.state.default_ttl_seconds = default_ttl_seconds
    app.state.admin_token = resolved_admin_token

    # ------------------------------------------------------------------
    # Infrastructure
    # ------------------------------------------------------------------

    def get_conn() -> sqlite3.Connection:
        conn = connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def require_admin(
        x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
    ) -> None:
        expected = app.state.admin_token
        if not expected:
            return
        if x_admin_token is None or not hmac.compare_digest(
            x_admin_token.encode("utf-8"), expected.encode("utf-8")
        ):
            raise Unauthorized("valid X-Admin-Token header required")

    def now() -> int:
        return _now_us(app.state.clock)

    @app.exception_handler(ApiError)
    async def _api_error_handler(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "request is invalid",
                    # Pydantic's ``ctx`` can hold exception objects; flatten to
                    # JSON-safe primitives so the client gets messages, not
                    # serialization errors.
                    "details": [
                        {
                            "loc": [str(part) for part in error.get("loc", ())],
                            "msg": str(error.get("msg", "")),
                            "type": str(error.get("type", "")),
                        }
                        for error in exc.errors()
                    ],
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": "http_error",
                    "message": str(exc.detail),
                    "details": None,
                }
            },
        )

    # ------------------------------------------------------------------
    # Visitor facing
    # ------------------------------------------------------------------

    @app.post("/api/experiments/{key}/claim")
    def claim(
        key: str,
        body: ClaimRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.claim_permit(
            conn,
            visitor_id=body.visitor_id,
            experiment_key=key,
            now_us=now(),
            ttl_seconds=body.ttl_seconds,
            default_ttl_seconds=app.state.default_ttl_seconds,
        )

    @app.post("/api/confirm")
    def confirm(
        body: ConfirmRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.confirm_exposure(
            conn,
            visitor_id=body.visitor_id,
            permit_token=body.permit_token,
            now_us=now(),
        )

    @app.get("/api/experiments")
    def public_experiments(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return {"experiments": service.list_experiments(conn)}

    @app.get("/api/visitors/{visitor_id:path}")
    def visitor(
        visitor_id: str, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        # Visitor ids are opaque product identifiers and may contain characters
        # such as "/" that a normal path segment would swallow.
        visitor_id = visitor_id.strip()
        if not visitor_id or len(visitor_id) > 200:
            raise NotFound("visitor id is empty or too long")

        # The catch-all experiment visitor route also naturally receives the
        # optional /gift and /trial-gift suffix aliases.
        gift_suffix = None
        for suffix in ("/trial-gift", "/gift"):
            if visitor_id.endswith(suffix):
                gift_suffix = suffix
                break
        if gift_suffix is not None:
            actual_visitor_id = visitor_id[: -len(gift_suffix)].rstrip("/")
            if actual_visitor_id:
                return trial_gift.get_registration_status(
                    conn, now_us=now(), visitor_id=actual_visitor_id
                )

        current_now = now()
        state = service.visitor_state(conn, visitor_id, current_now)
        # Also expose the current trial-gift state on the established visitor
        # read endpoint.  The gift call performs its own lazy expiry/queue pass.
        try:
            gift_state = trial_gift.get_registration_status(
                conn, now_us=current_now, visitor_id=visitor_id
            )
        except NotFound:
            gift_state = None
        state["trial_gift"] = gift_state
        state["gift"] = gift_state
        return state

    @app.get("/api/round")
    def public_round(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return service.get_round(conn)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"status": "ok"}

    # ------------------------------------------------------------------
    # Admin
    # ------------------------------------------------------------------

    admin = [Depends(require_admin)]

    @app.get("/api/admin/round", dependencies=admin)
    def admin_round(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return service.get_round(conn)

    @app.get("/api/admin/experiments", dependencies=admin)
    def admin_list(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return {"experiments": service.list_experiments(conn)}

    @app.post("/api/admin/experiments", dependencies=admin, status_code=201)
    def admin_create(
        body: ExperimentCreate,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.create_experiment(
            conn,
            key=body.key,
            name=body.name,
            variants=body.variants,
            tags=body.tags,
            now_us=now(),
        )

    @app.get("/api/admin/experiments/{key}", dependencies=admin)
    def admin_get(key: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return service.get_experiment(conn, key)

    @app.patch("/api/admin/experiments/{key}", dependencies=admin)
    def admin_update(
        key: str,
        body: ExperimentUpdate,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        # ``model_fields_set`` distinguishes "leave unchanged" from a real
        # value; both fields are optional on the wire.
        name = body.name if "name" in body.model_fields_set else _UNSET
        tags = body.tags if "tags" in body.model_fields_set else _UNSET
        return service.update_experiment(
            conn, key=key, name=name, tags=tags, now_us=now()
        )

    @app.post("/api/admin/experiments/{key}/pause", dependencies=admin)
    def admin_pause(key: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return service.set_experiment_paused(
            conn, key=key, paused=True, now_us=now()
        )

    @app.post("/api/admin/experiments/{key}/resume", dependencies=admin)
    def admin_resume(key: str, conn: sqlite3.Connection = Depends(get_conn)) -> dict:
        return service.set_experiment_paused(
            conn, key=key, paused=False, now_us=now()
        )

    @app.get("/api/admin/experiments/{key}/reservations", dependencies=admin)
    def admin_reservations(
        key: str,
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.experiment_reservations(
            conn, key, limit=limit, offset=offset
        )

    @app.get("/api/admin/experiments/{key}/exposures", dependencies=admin)
    def admin_exposures(
        key: str,
        limit: int = Query(default=100, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return service.experiment_exposures(conn, key, limit=limit, offset=offset)

    # ------------------------------------------------------------------
    # Identity merges (admin only; same token as every other admin route)
    # ------------------------------------------------------------------

    @app.post("/api/admin/identities/merge", dependencies=admin)
    @app.post("/api/admin/visitors/merge", dependencies=admin)
    def admin_merge_identities(
        body: IdentityMergeRequest,
        conn: sqlite3.Connection = Depends(get_conn),
    ) -> dict:
        return identities.merge_identities(
            conn,
            source_visitor_id=body.source_visitor_id,
            keep_visitor_id=body.keep_visitor_id,
            now_us=now(),
        )

    @app.get(
        "/api/admin/identities/{visitor_id:path}",
        dependencies=admin,
    )
    def admin_get_identity(
        visitor_id: str, conn: sqlite3.Connection = Depends(get_conn)
    ) -> dict:
        visitor_id = visitor_id.strip()
        if not visitor_id or len(visitor_id) > 200:
            raise NotFound("visitor id is empty or too long")
        return identities.get_identity(conn, visitor_id)

    # Trial-gift campaign endpoints.  They use the same database, clock,
    # envelope and admin token as the experiment endpoints.
    register_gift_routes(app)

    # Revenue settlement ledger: immutable config, order revisions, closes.
    from .settlement_api import register_settlement_routes

    register_settlement_routes(app)

    return app


# Importing the module must not touch the filesystem; the lifespan handler
# performs schema initialisation when the server (or a TestClient) starts.
app = create_app(init=False)
