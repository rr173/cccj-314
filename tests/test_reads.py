"""Reads distinguish reserved variants from confirmed exposures; admin auth."""

from __future__ import annotations

from conftest import ADMIN_HEADERS, claim, confirm, create_experiment


def test_visitor_read_separates_reservation_from_exposure(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["search"])

    alpha = claim(open_app, "alpha", "v1")
    beta = claim(open_app, "beta", "v1")
    confirm(open_app, "v1", beta["permit_token"])

    state = open_app.get("/api/visitors/v1").json()
    assert state["visitor_id"] == "v1"
    assert state["round"]["id"] == 1

    by_key = {entry["experiment"]["key"]: entry for entry in state["experiments"]}

    # Reserved but unconfirmed: variant present, exposure absent, permit live.
    assert by_key["alpha"]["reserved_variant"] == alpha["variant"]
    assert by_key["alpha"]["confirmed_exposure"] is None
    assert by_key["alpha"]["permits"][0]["status"] == "active"

    # Confirmed: exposure present with snapshot tags, permit consumed.
    exposure = by_key["beta"]["confirmed_exposure"]
    assert exposure is not None
    assert exposure["variant"] == beta["variant"]
    assert exposure["tags"] == ["search"]
    assert by_key["beta"]["permits"][0]["status"] == "consumed"
    # Permit tokens are secrets and must not be exposed by reads.
    assert "permit_token" not in by_key["beta"]["permits"][0]


def test_admin_reservations_keep_variant_stable(open_app):
    create_experiment(open_app, "alpha", tags=[])
    for index in range(5):
        claim(open_app, "alpha", f"v{index}")

    reservations = open_app.get(
        "/api/admin/experiments/alpha/reservations", params={"limit": 3}
    ).json()["reservations"]
    assert len(reservations) == 3
    assert all(item["variant"] in {"control", "treatment"} for item in reservations)


def test_visitor_read_accepts_opaque_ids_with_slashes(open_app):
    create_experiment(open_app, "alpha", tags=[])
    visitor = "acct/tenant-7/user-9"
    claim(open_app, "alpha", visitor)

    response = open_app.get(f"/api/visitors/{visitor}")
    assert response.status_code == 200
    assert response.json()["visitor_id"] == visitor
    assert response.json()["experiments"][0]["reserved_variant"] is not None


def test_unknown_experiment_is_404(open_app):
    response = open_app.post("/api/experiments/missing/claim", json={"visitor_id": "v1"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_duplicate_experiment_key_is_rejected(open_app):
    create_experiment(open_app, "alpha")
    response = open_app.post(
        "/api/admin/experiments",
        json={"key": "alpha", "variants": ["a", "b"]},
    )
    assert response.status_code == 409


def test_admin_requires_token_when_configured(client):
    assert client.get("/api/admin/experiments").status_code == 401
    assert (
        client.get("/api/admin/experiments", headers=ADMIN_HEADERS).status_code == 200
    )
    assert (
        client.post(
            "/api/admin/experiments",
            json={"key": "x", "variants": ["a"]},
            headers={"X-Admin-Token": "wrong"},
        ).status_code
        == 401
    )


def test_visitor_endpoints_do_not_require_admin(client):
    assert client.get("/api/experiments").status_code == 200
    assert client.get("/api/round").status_code == 200


def test_request_bodies_reject_unknown_fields(open_app):
    create_experiment(open_app, "alpha")
    response = open_app.post(
        "/api/experiments/alpha/claim",
        json={"visitor_id": "v1", "clicks": ["button"]},
    )
    assert response.status_code == 422
