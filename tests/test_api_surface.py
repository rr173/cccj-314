from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def test_paused_experiment_refuses_reclaim_of_exposed_visitor(open_app):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")
    exposure = confirm(open_app, "v1", permit["permit_token"])

    open_app.post("/api/admin/experiments/alpha/pause")

    blocked = open_app.post("/api/experiments/alpha/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    assert error_code(blocked) == "experiment_paused"

    # The confirmed exposure is still readable and unchanged.
    state = open_app.get("/api/visitors/v1").json()
    assert state["experiments"][0]["confirmed_exposure"]["variant"] == exposure["variant"]


def test_error_envelope_is_uniform(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])
    claim(open_app, "alpha", "v1")

    response = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "details"}

    missing = open_app.post("/api/experiments/nope/claim", json={"visitor_id": "v1"})
    assert missing.json()["error"]["code"] == "not_found"

    invalid = open_app.post("/api/experiments/alpha/claim", json={})
    assert invalid.json()["error"]["code"] == "validation_error"
    assert invalid.json()["error"]["details"][0]["msg"]


def test_health_and_openapi(open_app):
    assert open_app.get("/healthz").json() == {"status": "ok"}
    assert open_app.get("/openapi.json").status_code == 200
