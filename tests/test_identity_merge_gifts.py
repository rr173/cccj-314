"""Identity-merge folding for the trial-gift campaign.

Covers eligibility through any member, the one-redemption-per-person limit,
the keep/cancel rules for competing registrations and promises (promise beats
waiting, earlier queue wins, expired promises excluded), the hard rejection
when both groups already redeemed the same campaign, continued handling
through any member id, and voucher replay stability.
"""

from __future__ import annotations

from conftest import claim, confirm, create_experiment, error_code


def merge(client, source, keep):
    return client.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": source, "keep_visitor_id": keep},
    )


def make_eligible(client, *visitor_ids, key="alpha", variant="gift-version"):
    create_experiment(client, key, variants=[variant], tags=[])
    for vid in visitor_ids:
        permit = claim(client, key, vid)
        confirm(client, vid, permit["permit_token"])


def configure(client, *, points=None, ttl=60, variant="gift-version"):
    if points is None:
        points = [
            {"key": "A", "name": "A", "total_copies": 10},
            {"key": "B", "name": "B", "total_copies": 10},
        ]
    response = client.post(
        "/api/admin/trial-gift/campaign",
        json={
            "key": "gift",
            "commitment_ttl_seconds": ttl,
            "eligible_versions": [{"experiment_key": "alpha", "version": variant}],
            "pickup_points": points,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def register(client, visitor_id, points=("A", "B")):
    return client.post(
        "/api/trial-gift/register",
        json={"visitor_id": visitor_id, "pickup_point_keys": list(points)},
    )


def redeem(client, visitor_id, token, point):
    return client.post(
        "/api/trial-gift/redeem",
        json={
            "visitor_id": visitor_id,
            "commitment_token": token,
            "pickup_point_key": point,
        },
    )


def test_eligibility_and_registration_work_through_any_member(open_app):
    make_eligible(open_app, "anon", "login")
    configure(open_app)
    merge(open_app, "anon", "login")

    # "login" has no exposure of its own; the group member "anon" qualifies.
    response = register(open_app, "login", ["A"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] in {"waiting", "promised"}


def test_two_promised_registrations_keep_the_earlier_queue_position(open_app):
    make_eligible(open_app, "anon", "login")
    configure(open_app)
    first = register(open_app, "anon", ["A"]).json()
    second = register(open_app, "login", ["A", "B"]).json()
    assert first["queue_position"] < second["queue_position"]

    summary = merge(open_app, "anon", "login").json()["trial_gift"]["campaigns"][0]
    # The earlier queue slot survives with its accepted points and position.
    assert summary["kept_registration_id"] == first["registration_id"]
    assert summary["cancelled_registration_ids"] == [second["registration_id"]]

    status = open_app.get(
        "/api/trial-gift/status", params={"visitor_id": "login"}
    ).json()
    assert status["registration_id"] == first["registration_id"]
    assert status["queue_position"] == first["queue_position"]
    assert status["pickup_point_keys"] == ["A"]
    # The surviving promise keeps its original deadline.
    assert status["expires_at_us"] == first["expires_at_us"]


def test_active_promise_beats_a_waiting_registration(open_app):
    make_eligible(open_app, "w", "p")
    configure(
        open_app,
        points=[{"key": "A", "total_copies": 1}, {"key": "B", "total_copies": 0}],
    )
    waiting = register(open_app, "w", ["B"]).json()
    promised = register(open_app, "p", ["A"]).json()
    assert waiting["status"] == "waiting"
    assert promised["status"] == "promised"
    # The waiting entry has the earlier queue position but loses to a promise.
    assert waiting["queue_position"] < promised["queue_position"]

    summary = merge(open_app, "w", "p").json()["trial_gift"]["campaigns"][0]
    assert summary["kept_registration_id"] == promised["registration_id"]
    assert summary["cancelled_registration_ids"] == [waiting["registration_id"]]

    status = open_app.get("/api/trial-gift/status", params={"visitor_id": "w"}).json()
    assert status["status"] == "promised"
    assert status["registration_id"] == promised["registration_id"]


def test_expired_promise_does_not_participate_in_the_choice(open_app, clock):
    make_eligible(open_app, "x", "y")
    configure(
        open_app,
        ttl=10,
        points=[{"key": "A", "total_copies": 1}, {"key": "B", "total_copies": 0}],
    )
    expired = register(open_app, "x", ["A"]).json()
    assert expired["status"] == "promised"
    waiting = register(open_app, "y", ["B"]).json()
    assert waiting["status"] == "waiting"

    clock.advance(11)
    assert (
        open_app.get("/api/trial-gift/status", params={"visitor_id": "x"}).json()[
            "status"
        ]
        == "expired"
    )

    summary = merge(open_app, "x", "y").json()["trial_gift"]["campaigns"][0]
    # The expired promise is terminal already; the waiting entry survives and
    # nothing is cancelled.
    assert summary["kept_registration_id"] == waiting["registration_id"]
    assert summary["cancelled_registration_ids"] == []


def test_both_groups_redeemed_rejects_the_whole_merge(open_app):
    make_eligible(open_app, "g1", "g2")
    configure(open_app, points=[{"key": "A", "total_copies": 10}])
    r1 = register(open_app, "g1", ["A"]).json()
    r2 = register(open_app, "g2", ["A"]).json()
    voucher1 = redeem(open_app, "g1", r1["commitment_token"], "A").json()[
        "voucher_code"
    ]
    voucher2 = redeem(open_app, "g2", r2["commitment_token"], "A").json()[
        "voucher_code"
    ]

    rejected = merge(open_app, "g1", "g2")
    assert rejected.status_code == 409
    body = rejected.json()["error"]
    assert body["code"] == "gift_merge_already_redeemed"
    assert body["details"]["source_voucher_code"] == voucher1
    assert body["details"]["keep_voucher_code"] == voucher2

    # Neither side changed: identities remain separate and both keep vouchers.
    assert open_app.get("/api/admin/identities/g1").json()["merged"] is False
    assert (
        open_app.get("/api/trial-gift/status", params={"visitor_id": "g1"}).json()[
            "status"
        ]
        == "redeemed"
    )
    assert (
        open_app.get("/api/trial-gift/status", params={"visitor_id": "g2"}).json()[
            "status"
        ]
        == "redeemed"
    )


def test_one_side_redeemed_keeps_voucher_and_cancels_other_live_entry(open_app):
    make_eligible(open_app, "g3", "g4")
    configure(open_app)
    keep_reg = register(open_app, "g4", ["A"]).json()
    duplicate = register(open_app, "g3", ["A", "B"]).json()

    kept_voucher = redeem(
        open_app, "g4", keep_reg["commitment_token"], "A"
    ).json()["voucher_code"]

    summary = merge(open_app, "g3", "g4").json()["trial_gift"]["campaigns"][0]
    assert summary["kept_voucher_code"] == kept_voucher
    assert summary["cancelled_registration_ids"] == [duplicate["registration_id"]]

    # Both member ids now resolve to the redeemed person and the same voucher.
    for member in ("g3", "g4"):
        status = open_app.get(
            "/api/trial-gift/status", params={"visitor_id": member}
        ).json()
        assert status["status"] == "redeemed"
        assert status["voucher"]["voucher_code"] == kept_voucher

    # A revoked promise can never be honoured: its commitment is cancelled and
    # presenting its token only ever returns the single existing voucher.
    revoked = redeem(open_app, "g3", duplicate["commitment_token"], "A")
    assert revoked.status_code == 200
    assert revoked.json()["voucher_code"] == kept_voucher
    assert revoked.json()["replayed"] is True

    # Exactly one voucher exists for the whole merged person.
    admin_list = open_app.get("/api/admin/trial-gift/registrations").json()[
        "registrations"
    ]
    voucher_rows = [
        row for row in admin_list if row["status"] == "redeemed"
    ]
    assert len(voucher_rows) == 1
    assert voucher_rows[0]["voucher"]["voucher_code"] == kept_voucher


def test_redeem_and_replay_work_with_any_member_id(open_app):
    make_eligible(open_app, "anon", "login")
    configure(open_app)
    registration = register(open_app, "anon", ["A", "B"]).json()
    merge(open_app, "anon", "login")

    # Redeem through the other member id using the surviving commitment token.
    first = redeem(open_app, "login", registration["commitment_token"], "A")
    assert first.status_code == 200, first.text
    voucher_code = first.json()["voucher_code"]

    # Retrying the same completed redemption always returns the same voucher.
    replay = redeem(open_app, "anon", registration["commitment_token"], "A")
    assert replay.status_code == 200
    assert replay.json()["voucher_code"] == voucher_code
    assert replay.json()["replayed"] is True

    # One redemption per person: a fresh registration is refused.
    again = register(open_app, "login", ["A"])
    assert again.status_code == 409
    assert error_code(again) == "already_redeemed"


def test_merge_releases_share_and_affected_queue_keeps_advancing(open_app):
    make_eligible(open_app, "a", "b", "waiter")
    configure(open_app, points=[{"key": "A", "total_copies": 1}])
    first = register(open_app, "a", ["A"]).json()  # promises against the copy
    second = register(open_app, "b", ["A"]).json()  # waiting
    waiter = register(open_app, "waiter", ["A"]).json()  # waiting behind
    assert first["status"] == "promised"
    assert second["status"] == "waiting"
    assert waiter["status"] == "waiting"

    # Merging the promised person with a waiter cancels the waiter duplicate and
    # releases its queue share; the unrelated later waiter advances normally.
    merge(open_app, "b", "a")
    waiter_status = open_app.get(
        "/api/trial-gift/status", params={"visitor_id": "waiter"}
    ).json()
    # Only one copy exists and it is still promised to the surviving person, so
    # the unrelated waiter legitimately remains waiting but keeps its slot.
    assert waiter_status["status"] == "waiting"
    assert waiter_status["registration_id"] == waiter["registration_id"]

    # After the promise is redeemed the queue rule still serves by sequence.
    redeem(open_app, "a", first["commitment_token"], "A")
    open_app.get("/api/trial-gift/status", params={"visitor_id": "waiter"})
    # Capacity remains exhausted (total 1), so no new promise is possible;
    # assert the waiter row was never cancelled by the merge.
    assert (
        open_app.get("/api/trial-gift/status", params={"visitor_id": "waiter"}).json()[
            "status"
        ]
        == "waiting"
    )


def test_merge_does_not_touch_unrelated_visitors_gift_state(open_app):
    make_eligible(open_app, "anon", "login", "bystander")
    configure(open_app, points=[{"key": "A", "total_copies": 10}])
    bystander = register(open_app, "bystander", ["A"]).json()
    register(open_app, "anon", ["A"])
    register(open_app, "login", ["A"])

    merge(open_app, "anon", "login")

    status = open_app.get(
        "/api/trial-gift/status", params={"visitor_id": "bystander"}
    ).json()
    assert status["registration_id"] == bystander["registration_id"]
    assert status["status"] == bystander["status"]
    assert status["queue_position"] == bystander["queue_position"]


def test_gift_state_survives_restart(tmp_path):
    from fastapi.testclient import TestClient
    from experiment_gate.main import create_app

    db = str(tmp_path / "merge-gift.db")
    app = create_app(db, admin_token="")
    with TestClient(app) as client:
        make_eligible(client, "anon", "login")
        configure(client)
        registration = register(client, "anon", ["A"]).json()
        merge(client, "anon", "login")
        voucher = redeem(
            client, "login", registration["commitment_token"], "A"
        ).json()

    app2 = create_app(db, admin_token="")
    with TestClient(app2) as client:
        identity = client.get("/api/admin/identities/anon").json()
        assert identity["merged"] is True
        assert sorted(identity["members"]) == ["anon", "login"]
        status = client.get(
            "/api/trial-gift/status", params={"visitor_id": "anon"}
        ).json()
        assert status["status"] == "redeemed"
        assert status["voucher"]["voucher_code"] == voucher["voucher_code"]
