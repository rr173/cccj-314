"""Behavior tests for the flexible-point trial-gift campaign."""

from __future__ import annotations

import threading

from conftest import claim, confirm, create_experiment, error_code


def expose_version(client, visitor_id: str, key: str = "alpha") -> str:
    permit = claim(client, key, visitor_id)
    exposure = confirm(client, visitor_id, permit["permit_token"])
    return exposure["variant"]


def configure_gift(client, variant: str, *, points=None, ttl: int = 60, key="gift"):
    if points is None:
        points = [
            {"key": "A", "name": "A", "total_copies": 1},
            {"key": "B", "name": "B", "total_copies": 1},
        ]
    response = client.post(
        "/api/admin/trial-gift/campaign",
        json={
            "key": key,
            "commitment_ttl_seconds": ttl,
            "eligible_versions": [{"experiment_key": "alpha", "version": variant}],
            "pickup_points": points,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def register_gift(client, visitor_id, points=("A", "B"), **extra):
    payload = {"visitor_id": visitor_id, "pickup_point_keys": list(points), **extra}
    return client.post("/api/trial-gift/register", json=payload)


def redeem_gift(client, visitor_id, token, point):
    return client.post(
        "/api/trial-gift/redeem",
        json={
            "visitor_id": visitor_id,
            "commitment_token": token,
            "pickup_point_key": point,
        },
    )


def test_only_confirmed_exact_version_is_eligible_and_pause_is_irrelevant(open_app):
    create_experiment(open_app, "alpha", variants=["control", "treatment"], tags=[])
    variant = expose_version(open_app, "eligible")
    configure_gift(open_app, variant)

    # Assignment + active permit, but no confirmed exposure.
    claim(open_app, "alpha", "permit-only")
    blocked = register_gift(open_app, "permit-only")
    assert blocked.status_code == 409
    assert error_code(blocked) == "not_eligible"

    # Pausing after confirmation does not remove earned eligibility.
    open_app.post("/api/admin/experiments/alpha/pause")
    ok = register_gift(open_app, "eligible")
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "promised"


def test_skipped_waiter_keeps_position_and_does_not_block_fitting_waiter(open_app):
    create_experiment(open_app, "alpha", variants=["gift-version"], tags=[])
    variant = expose_version(open_app, "v1")
    expose_version(open_app, "v2")
    configure_gift(
        open_app,
        variant,
        points=[
            {"key": "A", "total_copies": 1},
            {"key": "B", "total_copies": 0},
        ],
    )

    first = register_gift(open_app, "v1", ["B"]).json()
    assert first["status"] == "waiting"
    assert first["queue_position"] == 1

    second = register_gift(open_app, "v2", ["A"]).json()
    assert second["status"] == "promised"
    assert second["queue_position"] == 2

    # Increasing B lets the skipped first waiter receive its promise on the
    # next lazy queue pass; its sequence does not move.
    updated = open_app.patch(
        "/api/admin/trial-gift/pickup-points/B", json={"total_copies": 1}
    )
    assert updated.status_code == 200, updated.text
    status_v1 = open_app.get("/api/trial-gift/status", params={"visitor_id": "v1"}).json()
    assert status_v1["status"] == "promised"
    assert status_v1["queue_position"] == 1


def test_flexible_matching_lists_only_safe_redemption_points(open_app):
    create_experiment(open_app, "alpha", variants=["gift-version"], tags=[])
    variant = expose_version(open_app, "flex")
    expose_version(open_app, "narrow")
    configure_gift(open_app, variant)

    flexible = register_gift(open_app, "flex", ["A", "B"]).json()
    narrow = register_gift(open_app, "narrow", ["A"]).json()
    assert flexible["status"] == narrow["status"] == "promised"

    status = open_app.get("/api/trial-gift/status", params={"visitor_id": "flex"}).json()
    # Choosing A would strand the A-only promise; B is the safe choice.
    assert status["available_pickup_point_keys"] == ["B"]

    bad = redeem_gift(open_app, "flex", flexible["commitment_token"], "A")
    assert bad.status_code == 409
    assert error_code(bad) == "pickup_point_unavailable"
    unchanged = open_app.get("/api/trial-gift/status", params={"visitor_id": "flex"}).json()
    assert unchanged["status"] == "promised"

    good = redeem_gift(open_app, "flex", flexible["commitment_token"], "B")
    assert good.status_code == 200, good.text
    voucher = good.json()["voucher_code"]
    replay = redeem_gift(open_app, "flex", flexible["commitment_token"], "B")
    assert replay.status_code == 200
    assert replay.json()["voucher_code"] == voucher
    assert replay.json()["replayed"] is True


def test_expiry_cancel_and_reregister_tail(open_app, clock):
    create_experiment(open_app, "alpha", variants=["control", "treatment"], tags=[])
    variant = expose_version(open_app, "v1")
    configure_gift(open_app, variant, ttl=30)

    first = register_gift(open_app, "v1", ["A"]).json()
    assert first["status"] == "promised"
    clock.advance(31)
    expired = open_app.get("/api/trial-gift/status", params={"visitor_id": "v1"}).json()
    assert expired["status"] == "expired"
    assert expired["expires_at"]

    second = register_gift(open_app, "v1", ["A"]).json()
    assert second["queue_position"] > first["queue_position"]
    cancelled = open_app.post("/api/trial-gift/cancel", json={"visitor_id": "v1"}).json()
    assert cancelled["status"] == "cancelled"

    third = register_gift(open_app, "v1", ["A"]).json()
    assert third["queue_position"] > second["queue_position"]


def test_capacity_cannot_go_below_redemptions_or_promises(open_app):
    create_experiment(open_app, "alpha", variants=["gift-version"], tags=[])
    variant = expose_version(open_app, "v1")
    expose_version(open_app, "v2")
    configure_gift(open_app, variant, points=[{"key": "A", "total_copies": 2}])

    first = register_gift(open_app, "v1", ["A"]).json()
    second = register_gift(open_app, "v2", ["A"]).json()
    assert first["status"] == second["status"] == "promised"

    # One reduction to one still covers both? No: two active promises need 2.
    blocked = open_app.patch(
        "/api/admin/trial-gift/pickup-points/A", json={"total_copies": 1}
    )
    assert blocked.status_code == 409
    assert error_code(blocked) == "gift_capacity_would_break_promises"

    voucher = redeem_gift(open_app, "v1", first["commitment_token"], "A")
    assert voucher.status_code == 200
    # Now one redeemed + one active promise still needs total capacity 2.
    blocked_again = open_app.patch(
        "/api/admin/trial-gift/pickup-points/A", json={"total_copies": 1}
    )
    assert blocked_again.status_code == 409

    ok = open_app.patch(
        "/api/admin/trial-gift/pickup-points/A", json={"total_copies": 3}
    )
    assert ok.status_code == 200, ok.text


def test_concurrent_identical_registrations_create_one_queue_row(tmp_path):
    from experiment_gate.main import create_app
    from fastapi.testclient import TestClient

    app = create_app(str(tmp_path / "gift-race.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", variants=["control"], tags=[])
        variant = expose_version(client, "racer")
        configure_gift(client, variant, points=[{"key": "A", "total_copies": 5}])
        barrier = threading.Barrier(5)

        def register_once():
            barrier.wait()
            return client.post(
                "/api/trial-gift/register",
                json={
                    "visitor_id": "racer",
                    "pickup_point_keys": ["A"],
                    "idempotency_key": "same-key",
                },
            ).json()["registration_id"]

        results: list = [None] * 5

        def runner(i):
            results[i] = register_once()

        threads = [threading.Thread(target=runner, args=(i,)) for i in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        ids = [result for result in results if isinstance(result, int)]
        assert len(ids) == 5
        assert set(ids) == {ids[0]}


def test_restart_keeps_voucher(tmp_path):
    from experiment_gate.main import create_app
    from fastapi.testclient import TestClient

    db = str(tmp_path / "restart-gift.db")
    app = create_app(db, admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", variants=["control"], tags=[])
        variant = expose_version(client, "v1")
        configure_gift(client, variant, points=[{"key": "A", "total_copies": 1}])
        reg = register_gift(client, "v1", ["A"]).json()
        voucher = redeem_gift(client, "v1", reg["commitment_token"], "A").json()

    app2 = create_app(db, admin_token="")
    with TestClient(app2) as client:
        status = client.get("/api/trial-gift/status", params={"visitor_id": "v1"})
        assert status.status_code == 200
        body = status.json()
        assert body["status"] == "redeemed"
        assert body["voucher"]["voucher_code"] == voucher["voucher_code"]
