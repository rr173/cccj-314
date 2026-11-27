"""Pause / resume semantics for permits and confirmed exposures."""

from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def test_pause_voids_unconfirmed_permits(open_app, clock):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")

    paused = open_app.post("/api/admin/experiments/alpha/pause")
    assert paused.status_code == 200
    assert paused.json()["experiment"]["status"] == "paused"
    assert paused.json()["voided_permits"] == 1

    rejected = open_app.post(
        "/api/confirm",
        json={"visitor_id": "v1", "permit_token": permit["permit_token"]},
    )
    assert rejected.status_code == 409
    assert error_code(rejected) == "permit_voided"

    # While paused, no new permit may be issued.
    blocked = open_app.post("/api/experiments/alpha/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    assert error_code(blocked) == "experiment_paused"


def test_resume_issues_new_permit_with_same_variant(open_app):
    create_experiment(open_app, "alpha", tags=[])
    first = claim(open_app, "alpha", "v1")
    open_app.post("/api/admin/experiments/alpha/pause")
    open_app.post("/api/admin/experiments/alpha/resume")

    second = claim(open_app, "alpha", "v1")
    assert second["variant"] == first["variant"]
    assert second["permit_token"] != first["permit_token"]
    confirm(open_app, "v1", second["permit_token"])


def test_voided_permit_cannot_be_reused_after_resume(open_app):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")
    open_app.post("/api/admin/experiments/alpha/pause")
    open_app.post("/api/admin/experiments/alpha/resume")

    reused = open_app.post(
        "/api/confirm",
        json={"visitor_id": "v1", "permit_token": permit["permit_token"]},
    )
    assert reused.status_code == 409
    assert error_code(reused) == "permit_voided"


def test_pause_does_not_clear_confirmed_exposure(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])

    permit = claim(open_app, "alpha", "v1")
    confirm(open_app, "v1", permit["permit_token"])

    open_app.post("/api/admin/experiments/alpha/pause")

    # Exposure survives the pause.
    exposures = open_app.get(
        "/api/admin/experiments/alpha/exposures"
    ).json()["exposures"]
    assert len(exposures) == 1

    # And still blocks the conflicting experiment.
    blocked = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409


def test_pause_only_voids_that_experiments_permits(open_app):
    create_experiment(open_app, "alpha", tags=[])
    create_experiment(open_app, "beta", tags=[])
    claim(open_app, "alpha", "v1")
    beta = claim(open_app, "beta", "v1")

    result = open_app.post("/api/admin/experiments/alpha/pause").json()
    assert result["voided_permits"] == 1

    confirm(open_app, "v1", beta["permit_token"])
