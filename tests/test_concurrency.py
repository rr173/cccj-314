"""Real concurrent requests against the SQLite-backed service.

These exercise the serialization guarantee: ``BEGIN IMMEDIATE`` means the
conflict re-check and the exposure insert cannot interleave across threads, so
at most one of two racing confirmations can succeed.
"""

from __future__ import annotations

import threading

from conftest import claim, confirm, create_experiment
from experiment_gate.main import create_app
from fastapi.testclient import TestClient


def _run_concurrently(functions, barrier: threading.Barrier):
    results: list = [None] * len(functions)

    def runner(index, fn):
        barrier.wait()
        try:
            results[index] = fn()
        except Exception as exc:  # pragma: no cover - surfaced in assertions
            results[index] = exc

    threads = [
        threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate(functions)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_racing_claims_for_conflicting_experiments_allow_only_one(tmp_path):
    app = create_app(str(tmp_path / "race.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=["checkout"])
        create_experiment(client, "beta", tags=["checkout"])

        barrier = threading.Barrier(2)

        def claim_alpha():
            return client.post(
                "/api/experiments/alpha/claim", json={"visitor_id": "v1"}
            ).status_code

        def claim_beta():
            return client.post(
                "/api/experiments/beta/claim", json={"visitor_id": "v1"}
            ).status_code

        statuses = _run_concurrently([claim_alpha, claim_beta], barrier)

        assert sorted(statuses) == [200, 409], statuses


def test_racing_confirmations_after_tag_edit_let_exactly_one_win(tmp_path):
    app = create_app(str(tmp_path / "race2.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=["checkout"])
        create_experiment(client, "beta", tags=["search"])

        alpha = claim(client, "alpha", "v1")
        beta = claim(client, "beta", "v1")

        # The edit makes the two held permits mutually exclusive.
        client.patch(
            "/api/admin/experiments/beta", json={"tags": ["search", "checkout"]}
        )

        barrier = threading.Barrier(2)

        def confirm_alpha():
            return client.post(
                "/api/confirm",
                json={"visitor_id": "v1", "permit_token": alpha["permit_token"]},
            ).status_code

        def confirm_beta():
            return client.post(
                "/api/confirm",
                json={"visitor_id": "v1", "permit_token": beta["permit_token"]},
            ).status_code

        statuses = _run_concurrently([confirm_alpha, confirm_beta], barrier)
        assert sorted(statuses) == [200, 409], statuses

        state = client.get("/api/visitors/v1").json()
        confirmed = [
            entry
            for entry in state["experiments"]
            if entry["confirmed_exposure"] is not None
        ]
        assert len(confirmed) == 1


def test_concurrent_claims_same_experiment_share_one_variant(tmp_path):
    app = create_app(str(tmp_path / "race3.db"), admin_token="")
    with TestClient(app) as client:
        create_experiment(client, "alpha", tags=[])
        barrier = threading.Barrier(5)

        def claim_once():
            return client.post(
                "/api/experiments/alpha/claim", json={"visitor_id": "v1"}
            ).json()

        results = _run_concurrently([claim_once for _ in range(5)], barrier)

        variants = {item["variant"] for item in results}
        assert len(variants) == 1
        assert all(item["state"] == "permit" for item in results)
