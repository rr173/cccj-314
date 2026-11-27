"""Admin tag edits: live tags for pending permits, snapshot for exposures."""

from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def test_new_tag_on_pending_permit_immediately_blocks(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["search"])

    claim(open_app, "alpha", "v1")
    claim(open_app, "beta", "v1")  # allowed: no shared tag yet

    # Revoke beta, then make the experiments conflict while alpha is pending.
    open_app.post("/api/admin/experiments/beta/pause")
    open_app.post("/api/admin/experiments/beta/resume")
    open_app.patch("/api/admin/experiments/beta", json={"tags": ["search", "checkout"]})

    blocked = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    details = blocked.json()["error"]["details"]["conflicts"]
    assert details[0]["reason"] == "active_permit"
    assert details[0]["shared_tags"] == ["checkout"]


def test_confirmed_exposure_uses_snapshot_not_live_tags(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])

    permit = claim(open_app, "alpha", "v1")
    confirm(open_app, "v1", permit["permit_token"])

    # Removing the tag now must not free the visitor: the exposure snapshot
    # keeps the old tag for the rest of the round.
    open_app.patch("/api/admin/experiments/alpha", json={"tags": []})

    blocked = open_app.post("/api/experiments/beta/claim", json={"visitor_id": "v1"})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["conflicts"][0]["shared_tags"] == ["checkout"]


def test_new_tag_on_experiment_does_not_retroactively_change_its_exposure(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["search"])

    permit = claim(open_app, "alpha", "v1")
    confirm(open_app, "v1", permit["permit_token"])

    # Adding "search" to alpha now does NOT make the confirmed exposure block
    # beta; only the tags at confirmation time matter.
    open_app.patch("/api/admin/experiments/alpha", json={"tags": ["checkout", "search"]})

    claim(open_app, "beta", "v1")


def test_tags_are_normalised_and_candidates_are_immutable(open_app):
    created = create_experiment(open_app, "alpha", variants=["a", "b"], tags=[" z ", "y", "y"])
    assert created["tags"] == ["y", "z"]

    updated = open_app.patch(
        "/api/admin/experiments/alpha", json={"tags": [" b ", "a", "a"]}
    )
    assert updated.status_code == 200
    assert updated.json()["tags"] == ["a", "b"]
    assert updated.json()["variants"] == ["a", "b"]

    rejected = open_app.patch(
        "/api/admin/experiments/alpha", json={"variants": ["a", "b", "c"]}
    )
    assert rejected.status_code == 422


def test_empty_patch_is_rejected(open_app):
    create_experiment(open_app, "alpha")
    response = open_app.patch("/api/admin/experiments/alpha", json={})
    assert response.status_code == 422


def test_concurrent_tag_edit_race_allows_only_first_confirm(open_app):
    """Two pending permits become mutually exclusive after a later tag edit.

    Confirmation compares only against confirmed exposures, so the first to
    confirm wins; the other can never confirm.  This is the documented
    resolution for admin edits that introduce a conflict between two permits
    already held by the same visitor.
    """

    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["search"])

    alpha = claim(open_app, "alpha", "v1")
    beta = claim(open_app, "beta", "v1")

    # Admin races a tag edit that makes them exclusive before either confirms.
    open_app.patch("/api/admin/experiments/beta", json={"tags": ["search", "checkout"]})

    confirm(open_app, "v1", alpha["permit_token"])

    loser = open_app.post(
        "/api/confirm", json={"visitor_id": "v1", "permit_token": beta["permit_token"]}
    )
    assert loser.status_code == 409
    assert error_code(loser) == "visitor_conflict"

    exposures = open_app.get("/api/visitors/v1").json()
    confirmed = [
        entry["confirmed_exposure"]
        for entry in exposures["experiments"]
        if entry["confirmed_exposure"] is not None
    ]
    assert len(confirmed) == 1
    assert confirmed[0]["tags"] == ["checkout"]
