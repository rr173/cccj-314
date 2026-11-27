"""Permit lifetime: unconfirmed permits block, expiry releases, confirmation is final."""

from __future__ import annotations

import pytest

from conftest import claim, confirm, create_experiment, error_code


def test_expired_unconfirmed_permit_releases_the_block(open_app, clock):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])

    claim(open_app, "alpha", "v1", ttl_seconds=10)
    blocked = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409

    clock.advance(11)
    claim(open_app, "beta", "v1")


def test_expired_permit_cannot_be_confirmed(open_app, clock):
    create_experiment(open_app, "alpha", tags=["checkout"])
    permit = claim(open_app, "alpha", "v1", ttl_seconds=5)
    clock.advance(6)

    response = open_app.post(
        "/api/confirm",
        json={"visitor_id": "v1", "permit_token": permit["permit_token"]},
    )
    assert response.status_code == 409
    assert error_code(response) == "permit_expired"


def test_confirming_before_expiry_makes_the_block_permanent_for_the_round(open_app, clock):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])

    permit = claim(open_app, "alpha", "v1", ttl_seconds=10)
    confirm(open_app, "v1", permit["permit_token"])

    # Long after the permit would have expired, the confirmed exposure still
    # excludes the visitor from the conflicting experiment.
    clock.advance(10_000)
    blocked = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    assert error_code(blocked) == "visitor_conflict"

    # It also excludes indefinitely after an admin edit removes the tag,
    # because the snapshot taken at confirmation is what constrains.
    open_app.patch("/api/admin/experiments/alpha", json={"tags": []})
    still_blocked = open_app.post(
        "/api/experiments/beta/claim", json={"visitor_id": "v1"}
    )
    assert still_blocked.status_code == 409


def test_confirm_is_single_use(open_app):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")
    confirm(open_app, "v1", permit["permit_token"])

    replay = open_app.post(
        "/api/confirm",
        json={"visitor_id": "v1", "permit_token": permit["permit_token"]},
    )
    assert replay.status_code == 409
    assert error_code(replay) == "permit_used"

    # Exactly one exposure was recorded.
    exposures = open_app.get(
        "/api/admin/experiments/alpha/exposures"
    ).json()["exposures"]
    assert len(exposures) == 1


def test_confirm_rejects_foreign_visitor_and_unknown_token(open_app):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")

    foreign = open_app.post(
        "/api/confirm",
        json={"visitor_id": "v2", "permit_token": permit["permit_token"]},
    )
    assert foreign.status_code == 409
    assert error_code(foreign) == "permit_visitor_mismatch"

    unknown = open_app.post(
        "/api/confirm", json={"visitor_id": "v1", "permit_token": "nope"}
    )
    assert unknown.status_code == 409
    assert error_code(unknown) == "permit_not_found"


def test_non_ascii_visitor_id_works_end_to_end(open_app):
    create_experiment(open_app, "alpha", tags=[])
    visitor = "访客-🦊-42"
    permit = claim(open_app, "alpha", visitor)
    confirm(open_app, visitor, permit["permit_token"])

    # Another visitor holding the same permit token is still refused.
    foreign = open_app.post(
        "/api/confirm",
        json={"visitor_id": "别的访客", "permit_token": permit["permit_token"]},
    )
    assert foreign.status_code == 409
    assert error_code(foreign) == "permit_visitor_mismatch"


def test_permit_before_render_requires_confirmation(open_app):
    """A permit alone records no exposure; only confirm does."""

    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "v1")

    state = open_app.get("/api/visitors/v1").json()
    entry = state["experiments"][0]
    assert entry["reserved_variant"] == permit["variant"]
    assert entry["confirmed_exposure"] is None
    assert entry["permits"][0]["status"] == "active"


@pytest.mark.parametrize("ttl", [0, -1, 3601])
def test_out_of_range_ttl_is_rejected(open_app, ttl):
    create_experiment(open_app, "alpha", tags=[])
    response = open_app.post(
        "/api/experiments/alpha/claim",
        json={"visitor_id": "v1", "ttl_seconds": ttl},
    )
    assert response.status_code == 422
