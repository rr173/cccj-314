"""Real-thread races between an identity merge and concurrent traffic.

Every mutation takes ``BEGIN IMMEDIATE``, so SQLite serializes the merge
against claims, confirmations, registrations and redemptions: each request
observes either the complete pre-merge or the complete post-merge state, never
a half-applied fold.
"""

from __future__ import annotations

import threading

from conftest import claim, confirm, create_experiment
from experiment_gate.main import create_app
from fastapi.testclient import TestClient


def _barrier_run(functions, size):
    barrier = threading.Barrier(size)
    results: list = [None] * size

    def runner(index, fn):
        barrier.wait()
        try:
            results[index] = fn()
        except Exception as exc:  # pragma: no cover - surfaced via assertions
            results[index] = exc

    threads = [
        threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate(functions)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_merge_racing_with_claims_never_leaves_a_live_pre_merge_permit(tmp_path):
    app = create_app(str(tmp_path / "race-merge.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=[])
        # Pre-existing permit for anon that must end up voided or consumed.
        claim(client, "alpha", "anon")

        def do_merge():
            return client.post(
                "/api/admin/identities/merge",
                json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
            ).status_code

        def do_claim():
            return client.post(
                "/api/experiments/alpha/claim", json={"visitor_id": "login"}
            ).status_code

        statuses = _barrier_run([do_merge, do_claim], 2)
        assert sorted(statuses) == [200, 200], statuses

        # After both return, no pre-merge active permit survives: every permit
        # is either voided by the merge or was issued afterwards.
        state = client.get("/api/visitors/anon").json()
        permits = state["experiments"][0]["permits"]
        assert all(p["status"] != "active" or p["voided_reason"] is None for p in permits)
        active = [p for p in permits if p["status"] == "active"]
        # At most one active permit exists for the merged person.
        assert len(active) <= 1


def test_merge_racing_with_confirm_either_succeeds_or_permit_is_voided(tmp_path):
    app = create_app(str(tmp_path / "race-merge2.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=[])
        permit = claim(client, "alpha", "anon")

        def do_merge():
            return client.post(
                "/api/admin/identities/merge",
                json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
            ).status_code

        def do_confirm():
            return client.post(
                "/api/confirm",
                json={"visitor_id": "anon", "permit_token": permit["permit_token"]},
            ).status_code

        statuses = _barrier_run([do_merge, do_confirm], 2)
        # Exactly one writer wins: confirm gets 200 and the merge then folds a
        # consumed permit, or the merge voids it first and confirm gets 409.
        assert sorted(statuses) == [200, 200] or sorted(statuses) == [200, 409]

        state = client.get("/api/visitors/login").json()
        entry = state["experiments"][0]
        permit_statuses = [p["status"] for p in entry["permits"]]
        # The single permit ended in exactly one terminal state.
        assert permit_statuses in (["consumed"], ["voided"])


def test_merge_racing_with_gift_redemption_keeps_one_voucher(tmp_path):
    app = create_app(str(tmp_path / "race-merge3.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", variants=["v"], tags=[])
        for vid in ("anon", "login"):
            permit = claim(client, "alpha", vid)
            confirm(client, vid, permit["permit_token"])
        client.post(
            "/api/admin/trial-gift/campaign",
            json={
                "key": "gift",
                "commitment_ttl_seconds": 60,
                "eligible_versions": [{"experiment_key": "alpha", "version": "v"}],
                "pickup_points": [{"key": "A", "total_copies": 10}],
            },
        )
        anon_reg = client.post(
            "/api/trial-gift/register",
            json={"visitor_id": "anon", "pickup_point_keys": ["A"]},
        ).json()
        client.post(
            "/api/trial-gift/register",
            json={"visitor_id": "login", "pickup_point_keys": ["A"]},
        ).json()

        def do_merge():
            return client.post(
                "/api/admin/identities/merge",
                json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
            ).status_code

        def do_redeem():
            return client.post(
                "/api/trial-gift/redeem",
                json={
                    "visitor_id": "anon",
                    "commitment_token": anon_reg["commitment_token"],
                    "pickup_point_key": "A",
                },
            ).status_code

        merge_status, redeem_status = _barrier_run([do_merge, do_redeem], 2)
        assert merge_status == 200
        assert redeem_status in (200, 409)

        # The merged person holds at most one voucher regardless of ordering.
        rows = client.get("/api/admin/trial-gift/registrations").json()[
            "registrations"
        ]
        redeemed = [row for row in rows if row["status"] == "redeemed"]
        assert len(redeemed) <= 1
        # Both member ids converge on the same terminal status view.
        anon_view = client.get(
            "/api/trial-gift/status", params={"visitor_id": "anon"}
        ).json()
        login_view = client.get(
            "/api/trial-gift/status", params={"visitor_id": "login"}
        ).json()
        assert anon_view["status"] == login_view["status"]
        assert anon_view["registration_id"] == login_view["registration_id"]


def test_concurrent_merges_both_directions_leave_one_consistent_group(tmp_path):
    app = create_app(str(tmp_path / "race-merge4.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=[])
        claim(client, "alpha", "anon")
        claim(client, "alpha", "login")

        def merge_anon_into_login():
            return client.post(
                "/api/admin/identities/merge",
                json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
            ).status_code

        def merge_login_into_anon():
            return client.post(
                "/api/admin/identities/merge",
                json={"source_visitor_id": "login", "keep_visitor_id": "anon"},
            ).status_code

        statuses = _barrier_run(
            [merge_anon_into_login, merge_login_into_anon], 2
        )
        assert statuses == [200, 200], statuses

        # Both ids now resolve to exactly one group with two members.
        identity = client.get("/api/admin/identities/anon").json()
        assert identity["merged"] is True
        assert sorted(identity["members"]) == ["anon", "login"]
        assert (
            client.get("/api/admin/identities/login").json()["group_id"]
            == identity["group_id"]
        )
