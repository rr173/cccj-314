"""Admin identity-merge: experiment-side folding rules.

An identity group treats several stable visitor ids as one person.  These
tests cover: primary-id survival, idempotent re-merges, immutable exposure
history, person-level variant convergence, voiding of unconfirmed permits,
and the merged view returned by the visitor read endpoint.
"""

from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def merge(client, source, keep, *, headers=None):
    headers = headers if headers is not None else {"X-Admin-Token": "test-admin-token"}
    return client.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": source, "keep_visitor_id": keep},
        headers=headers,
    )


def expose(client, visitor_id, key="alpha"):
    permit = claim(client, key, visitor_id)
    result = confirm(client, visitor_id, permit["permit_token"])
    return permit, result


def test_merge_returns_kept_group_primary_and_membership(open_app):
    create_experiment(open_app, "alpha", tags=[])
    claim(open_app, "alpha", "anon")
    claim(open_app, "alpha", "login")

    response = merge(open_app, "anon", "login")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["merged"] is True
    assert body["idempotent"] is False
    # The kept group's current primary id (here "login") always survives.
    assert body["primary_visitor_id"] == "login"
    assert sorted(body["members"]) == ["anon", "login"]
    assert body["identity"]["primary_visitor_id"] == "login"


def test_unknown_ids_are_lazily_grouped_and_primary_is_the_keep_id(open_app):
    response = merge(open_app, "ghost-a", "ghost-b")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["primary_visitor_id"] == "ghost-b"
    assert sorted(body["members"]) == ["ghost-a", "ghost-b"]
    assert body["experiment"]["voided_permits"] == 0


def test_repeat_merge_is_idempotent_and_does_not_void_new_permits(open_app):
    create_experiment(open_app, "alpha", tags=[])
    merge(open_app, "anon", "login")

    # A permit issued *after* the first merge must survive a repeat request.
    permit = claim(open_app, "alpha", "anon")
    repeat = merge(open_app, "anon", "login")
    assert repeat.status_code == 200
    assert repeat.json()["idempotent"] is True
    assert repeat.json()["primary_visitor_id"] == "login"

    # The freshly issued permit is still active and confirmable.
    confirmed = confirm(open_app, "anon", permit["permit_token"])
    assert confirmed["variant"] == permit["variant"]
    state = open_app.get("/api/visitors/anon").json()
    assert state["experiments"][0]["permits"][0]["status"] == "consumed"


def test_merge_voids_every_unconfirmed_permit_of_both_groups(open_app):
    create_experiment(open_app, "alpha", tags=[])
    create_experiment(open_app, "beta", tags=[])
    anon_permit = claim(open_app, "alpha", "anon")
    login_permit = claim(open_app, "beta", "login")

    body = merge(open_app, "anon", "login").json()
    assert body["experiment"]["voided_permits"] == 2

    for token in (anon_permit["permit_token"], login_permit["permit_token"]):
        rejected = open_app.post(
            "/api/confirm", json={"visitor_id": "anon", "permit_token": token}
        )
        assert rejected.status_code == 409
        assert error_code(rejected) == "permit_voided"

    # The frontend must re-claim; the new permit is a different token.
    new_permit = claim(open_app, "alpha", "anon")
    assert new_permit["permit_token"] != anon_permit["permit_token"]


def test_confirmed_exposure_history_is_never_modified(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    _, exposure = expose(open_app, "anon", "alpha")
    claim(open_app, "alpha", "login")

    merge(open_app, "anon", "login")

    state = open_app.get("/api/visitors/login").json()
    entry = state["experiments"][0]
    historical = entry["confirmed_exposures"]
    assert len(historical) == 1
    # Original visitor id, variant, time and snapshot tags are all preserved.
    assert historical[0]["visitor_id"] == "anon"
    assert historical[0]["variant"] == exposure["variant"]
    assert historical[0]["confirmed_at"] == exposure["confirmed_at"]
    assert historical[0]["tags"] == ["checkout"]


def test_old_exposures_keep_constraining_new_experiments_after_merge(open_app):
    create_experiment(open_app, "alpha", tags=["checkout"])
    create_experiment(open_app, "beta", tags=["checkout"])
    expose(open_app, "anon", "alpha")

    merge(open_app, "anon", "login")

    # "login" is the same person and must be blocked by anon's alpha exposure.
    blocked = open_app.post(
        "/api/experiments/beta/claim", json={"visitor_id": "login"}
    )
    assert blocked.status_code == 409
    assert error_code(blocked) == "visitor_conflict"
    conflict = blocked.json()["error"]["details"]["conflicts"][0]
    assert conflict["reason"] == "confirmed_exposure"
    assert conflict["visitor_id"] == "anon"


def test_earliest_confirmed_exposure_version_wins_for_future_claims(open_app):
    create_experiment(open_app, "alpha", variants=["a1", "a2"], tags=[])

    # Pick two visitor ids whose deterministic hashes land on different
    # variants, so the "earliest exposure wins" rule is observable.
    from experiment_gate.service import _variant_for

    variants = ["a1", "a2"]
    by_variant: dict[str, str] = {}
    for number in range(200):
        vid = f"visitor-{number}"
        by_variant.setdefault(_variant_for(1, "alpha", vid, variants), vid)
        if len(by_variant) == 2:
            break
    # The fake clock has second-ish resolution and both confirms land in the
    # same instant, so the documented same-time tie-break (smaller original
    # visitor id) decides the surviving version.  Name the smaller-id visitor
    # explicitly and give it the expectation rather than assuming insertion
    # order is the deciding factor.
    id_a1, id_a2 = by_variant["a1"], by_variant["a2"]
    if id_a1 < id_a2:
        earlier_id, later_id = id_a1, id_a2
    else:
        earlier_id, later_id = id_a2, id_a1
    expected_variant = _variant_for(1, "alpha", earlier_id, variants)

    first_permit = claim(open_app, "alpha", earlier_id)
    confirm(open_app, earlier_id, first_permit["permit_token"])
    second_permit = claim(open_app, "alpha", later_id)
    confirm(open_app, later_id, second_permit["permit_token"])
    assert first_permit["variant"] != second_permit["variant"]

    merge(open_app, earlier_id, later_id)

    # Re-claim through either member returns the surviving variant.
    for member in (earlier_id, later_id):
        re_claim = open_app.post(
            "/api/experiments/alpha/claim", json={"visitor_id": member}
        ).json()
        assert re_claim["state"] == "already_exposed"
        assert re_claim["variant"] == expected_variant
        assert re_claim["effective_variant"] == expected_variant
        assert re_claim["permit_token"] is None


def test_assignment_only_version_is_used_when_no_exposure_exists(open_app):
    create_experiment(open_app, "alpha", variants=["a1", "a2"], tags=[])
    anon_permit = claim(open_app, "alpha", "anon")  # assignment + active permit
    # "login" has no reservation at all before the merge.
    merge(open_app, "anon", "login")

    # login's first claim now inherits the version anon reserved.
    login_claim = claim(open_app, "alpha", "login")
    assert login_claim["variant"] == anon_permit["variant"]
    assert login_claim["effective_variant"] == anon_permit["variant"]


def test_tie_on_confirmation_time_prefers_smaller_original_visitor_id(open_app):
    create_experiment(open_app, "alpha", variants=["a1", "a2"], tags=[])
    permit_z = claim(open_app, "alpha", "z-id")
    permit_a = claim(open_app, "alpha", "a-id")
    # Confirm in an order that does not decide the rule; the clock resolution
    # makes both confirmations share the same instant.
    confirm(open_app, "z-id", permit_z["permit_token"])
    confirm(open_app, "a-id", permit_a["permit_token"])
    if permit_z["variant"] == permit_a["variant"]:
        return  # tie only observable when hashes differ

    merge(open_app, "z-id", "a-id")
    body = open_app.post(
        "/api/experiments/alpha/claim", json={"visitor_id": "z-id"}
    ).json()
    # Same timestamp -> lexicographically smaller original visitor id wins.
    assert body["variant"] == permit_a["variant"]


def test_visitor_read_distinguishes_effective_version_from_real_exposures(open_app):
    create_experiment(open_app, "alpha", tags=[])
    permit = claim(open_app, "alpha", "anon")
    confirm(open_app, "anon", permit["permit_token"])
    claim(open_app, "alpha", "login")

    merge(open_app, "anon", "login")

    for member in ("anon", "login"):
        state = open_app.get(f"/api/visitors/{member}").json()
        assert state["identity"]["merged"] is True
        assert state["identity"]["primary_visitor_id"] == "login"
        entry = state["experiments"][0]
        # One person-level effective version, one genuinely confirmed exposure.
        assert entry["effective_variant"] == permit["variant"]
        assert entry["has_confirmed_exposure"] is True
        assert len(entry["confirmed_exposures"]) == 1
        assert entry["confirmed_exposures"][0]["visitor_id"] == "anon"


def test_new_exposure_after_merge_records_the_visiting_original_id(open_app):
    create_experiment(open_app, "alpha", tags=[])
    create_experiment(open_app, "beta", tags=[])
    expose(open_app, "anon", "alpha")
    merge(open_app, "anon", "login")

    beta_permit = claim(open_app, "beta", "login")
    result = confirm(open_app, "login", beta_permit["permit_token"])
    # The exposure keeps the original id presented on this visit.
    assert result["visitor_id"] == "login"
    assert result["requested_visitor_id"] == "login"

    state = open_app.get("/api/visitors/anon").json()
    beta_entry = next(
        item for item in state["experiments"] if item["experiment"]["key"] == "beta"
    )
    assert beta_entry["confirmed_exposures"][0]["visitor_id"] == "login"


def test_any_member_id_can_confirm_a_permit_held_by_another_member(open_app):
    create_experiment(open_app, "alpha", tags=[])
    claim(open_app, "alpha", "anon")
    merge(open_app, "anon", "login")
    # The merge voided the old permit; issue a fresh one as anon, confirm as
    # login to prove member-level permit acceptance.
    fresh = claim(open_app, "alpha", "anon")
    result = confirm(open_app, "login", fresh["permit_token"])
    assert result["visitor_id"] == "anon"


def test_non_member_still_cannot_use_the_permit(open_app):
    create_experiment(open_app, "alpha", tags=[])
    claim(open_app, "alpha", "anon")
    merge(open_app, "anon", "login")
    fresh = claim(open_app, "alpha", "anon")
    foreign = open_app.post(
        "/api/confirm",
        json={"visitor_id": "stranger", "permit_token": fresh["permit_token"]},
    )
    assert foreign.status_code == 409
    assert error_code(foreign) == "permit_visitor_mismatch"


def test_transitive_merges_collapse_into_one_group_under_keep_primary(open_app):
    create_experiment(open_app, "alpha", tags=[])
    for vid in ("a", "b", "c"):
        claim(open_app, "alpha", vid)
    merge(open_app, "a", "b")
    second = merge(open_app, "b", "c").json()
    assert second["primary_visitor_id"] == "c"
    assert sorted(second["members"]) == ["a", "b", "c"]

    identity = open_app.get("/api/admin/identities/a").json()
    assert identity["primary_visitor_id"] == "c"
    assert sorted(identity["members"]) == ["a", "b", "c"]


def test_merge_requires_admin_token(client, open_app):
    # Authenticated app rejects an anonymous merge call.
    denied = client.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "a", "keep_visitor_id": "b"},
    )
    assert denied.status_code == 401
    assert error_code(denied) == "unauthorized"

    allowed = merge(client, "a", "b")
    assert allowed.status_code == 200


def test_merge_rejects_equal_or_blank_ids(open_app):
    same = open_app.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "x", "keep_visitor_id": "x"},
    )
    assert same.status_code == 422
    blank = open_app.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "  ", "keep_visitor_id": "y"},
    )
    assert blank.status_code == 422
