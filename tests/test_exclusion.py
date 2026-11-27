"""Mutual exclusion derived from directly shared tags only."""

from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def test_shared_tag_blocks_permit(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout", "mobile"])

    claim(open_app, "alpha", "v1")

    response = open_app.post(
        "/api/experiments/beta/claim", json={"visitor_id": "v1"}
    )
    assert response.status_code == 409
    assert error_code(response) == "visitor_conflict"
    details = response.json()["error"]["details"]
    assert details["conflicts"][0]["experiment_key"] == "alpha"
    assert details["conflicts"][0]["shared_tags"] == ["checkout"]


def test_no_shared_tag_allows_both(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["search"])

    claim(open_app, "alpha", "v1")
    claim(open_app, "beta", "v1")


def test_exclusion_is_not_transitive(open_app):
    # A-B share "x", B-C share "y", A and C share nothing.  Holding A and
    # holding C must both be possible: only direct intersections count.
    create_experiment(open_app, "a", tags=["x"])
    create_experiment(open_app, "b", tags=["x", "y"])
    create_experiment(open_app, "c", tags=["y"])

    permit_a = claim(open_app, "a", "v1")
    permit_c = claim(open_app, "c", "v1")
    confirm(open_app, "v1", permit_a["permit_token"])
    confirm(open_app, "v1", permit_c["permit_token"])

    # And B is now excluded by both confirmed exposures, still direct.
    blocked = open_app.post("/api/experiments/b/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    blocked_keys = {c["experiment_key"] for c in blocked.json()["error"]["details"]["conflicts"]}
    assert blocked_keys == {"a", "c"}


def test_conflict_is_per_visitor(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])

    # One visitor's engagement must not block anybody else's claim.
    claim(open_app, "alpha", "v1")
    claim(open_app, "beta", "v2")

    # v2 is only blocked by what v2 itself holds.
    blocked = open_app.post("/api/experiments/alpha/claim", json={"visitor_id": "v2"})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["conflicts"][0]["experiment_key"] == "beta"


def test_empty_tags_never_conflict(open_app):
    create_experiment(open_app, "alpha", tags=[])
    create_experiment(open_app, "beta", tags=[])
    claim(open_app, "alpha", "v1")
    claim(open_app, "beta", "v1")
