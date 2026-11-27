"""Variant stability: same visitor, same experiment, same version."""

from __future__ import annotations

from conftest import claim, confirm, create_experiment

from experiment_gate.service import _variant_for


def test_variant_is_stable_across_permit_reissue_and_pauses(open_app, clock):
    create_experiment(open_app, "landing", tags=["homepage"])

    first = claim(open_app, "landing", "visitor-1", ttl_seconds=30)
    assert first["variant"] in {"control", "treatment"}

    # Re-claim while the permit is still live returns the same permit/variant.
    again = claim(open_app, "landing", "visitor-1")
    assert again["variant"] == first["variant"]
    assert again["permit_token"] == first["permit_token"]
    assert again["reused_active_permit"] is True

    # Let it lapse, pause and resume: new permit, still the same version.
    clock.advance(31)
    open_app.post("/api/admin/experiments/landing/pause")
    open_app.post("/api/admin/experiments/landing/resume")
    third = claim(open_app, "landing", "visitor-1")
    assert third["variant"] == first["variant"]
    assert third["permit_token"] != first["permit_token"]


def test_variant_is_stable_after_confirmation(open_app):
    create_experiment(open_app, "pricing", tags=[])
    permit = claim(open_app, "pricing", "visitor-2")
    exposure = confirm(open_app, "visitor-2", permit["permit_token"])

    reclaim = claim(open_app, "pricing", "visitor-2")
    assert reclaim["state"] == "already_exposed"
    assert reclaim["variant"] == exposure["variant"]
    assert reclaim["permit_token"] is None


def test_assignment_is_deterministic_and_spread(open_app):
    create_experiment(open_app, "banner", variants=["a", "b", "c"], tags=[])
    seen = set()
    for index in range(60):
        payload = claim(open_app, "banner", f"visitor-{index}")
        seen.add(payload["variant"])
        assert payload["variant"] == _variant_for(1, "banner", f"visitor-{index}", ["a", "b", "c"])
    assert seen == {"a", "b", "c"}


def test_different_visitors_can_get_different_variants(open_app):
    create_experiment(open_app, "nav", tags=[])
    variants = {claim(open_app, "nav", f"visitor-{i}")["variant"] for i in range(30)}
    assert len(variants) == 2
