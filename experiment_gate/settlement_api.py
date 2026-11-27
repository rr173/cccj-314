"""HTTP wiring for the revenue settlement ledger.

All endpoints are machine-to-machine and use the same ``X-Admin-Token``
mechanism as the other admin endpoints (the token is optional when the
service runs without ``EXPERIMENT_GATE_ADMIN_TOKEN``).  The domain logic and
transactions live in :mod:`experiment_gate.settlement`.
"""

from __future__ import annotations

import hmac
import sqlite3

from fastapi import APIRouter, Depends, Header, Request

from . import settlement
from .db import connect
from .errors import Unauthorized
from .settlement_models import (
    BatchCloseRequest,
    OrderSnapshotRequest,
    SettlementConfigRequest,
)


def _db(request: Request):
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _now_us(request: Request) -> int:
    return int(request.app.state.clock() * 1_000_000)


def register_settlement_routes(app) -> None:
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

    router = APIRouter(
        prefix="/api/admin/settlement",
        dependencies=[Depends(require_admin)],
        tags=["settlement"],
    )

    @router.put("/config")
    @router.post("/config")
    def enable_config(
        body: SettlementConfigRequest,
        request: Request,
        conn: sqlite3.Connection = Depends(_db),
    ) -> dict:
        return settlement.enable_config(
            conn,
            experiment_keys=body.experiment_keys,
            lookback_seconds=body.lookback_seconds,
            now_us=_now_us(request),
        )

    @router.get("/config")
    def get_config(conn: sqlite3.Connection = Depends(_db)) -> dict:
        return settlement.get_config(conn)

    @router.post("/orders")
    def submit_order(
        body: OrderSnapshotRequest,
        request: Request,
        conn: sqlite3.Connection = Depends(_db),
    ) -> dict:
        return settlement.submit_order(
            conn,
            order_id=body.order_id,
            revision=body.revision,
            visitor_id=body.visitor_id,
            paid_at_us=settlement.datetime_to_us(body.paid_at),
            paid_amount=body.paid_amount,
            refunded_amount=body.refunded_amount,
            now_us=_now_us(request),
        )

    # Opaque order ids may contain characters such as "/".
    @router.get("/orders/{order_id:path}")
    def get_order(order_id: str, conn: sqlite3.Connection = Depends(_db)) -> dict:
        order_id = order_id.strip()
        return settlement.get_order(conn, order_id)

    @router.post("/batches/close")
    def close_batch(
        body: BatchCloseRequest,
        request: Request,
        conn: sqlite3.Connection = Depends(_db),
    ) -> dict:
        return settlement.close_batch(
            conn, batch_key=body.batch_id, now_us=_now_us(request)
        )

    @router.get("/batches")
    def list_batches(conn: sqlite3.Connection = Depends(_db)) -> dict:
        return settlement.list_batches(conn)

    @router.get("/batches/{batch_id:path}")
    def get_batch(batch_id: str, conn: sqlite3.Connection = Depends(_db)) -> dict:
        batch_id = batch_id.strip()
        return settlement.get_batch(conn, batch_id)

    app.include_router(router)
