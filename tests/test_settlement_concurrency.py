"""Concurrency and durability guarantees of the settlement ledger.

``BEGIN IMMEDIATE`` serializes every mutation, so an order revision and a
close cannot interleave: each revision lands completely before or completely
after a close.  These tests drive real threads against one SQLite file.
"""

from __future__ import annotations

import threading

from fastapi.testclient import TestClient

from experiment_gate.main import create_app
from settlement_helpers import SETTLEMENT, close_batch, enable_ledger, expose, submit


class Clock:
    def __init__(self):
        self.now = 1704067200.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _make_client(tmp_path, token=""):
    clock = Clock()
    application = create_app(str(tmp_path / "settle.db"), clock=clock, admin_token=token)
    client = TestClient(app=application)
    return client, application, clock


def _snapshot(order_id, revision, *, paid=1000, refunded=0):
    return {
        "order_id": order_id,
        "revision": revision,
        "visitor_id": "u1",
        "paid_at": "2024-01-01T00:10:00+00:00",
        "paid_amount": paid,
        "refunded_amount": refunded,
    }


def _run_concurrently(functions, *, width=2):
    barrier = threading.Barrier(width)
    results = [None] * len(functions)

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


def test_racing_revisions_and_close_never_lose_or_double_settle(tmp_path):
    client, app, _ = _make_client(tmp_path)
    with client:
        client.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        enable_ledger(client, ["alpha"], 3600)
        expose(client, "alpha", "u1")
        submit(client, _snapshot("o1", 1))

    # 40 order revisions race against 20 closes on separate connections.
    def push_revision(i):
        with TestClient(app=app) as c:
            return submit(c, _snapshot("o1", i + 2, refunded=i)).status_code

    def push_close(i):
        with TestClient(app=app) as c:
            return close_batch(c, f"race-batch-{i}").status_code

    revision_fns = [lambda i=i: push_revision(i) for i in range(40)]
    close_fns = [lambda i=i: push_close(i) for i in range(20)]
    statuses = _run_concurrently(revision_fns + close_fns, width=60)
    assert all(status == 200 for status in statuses), statuses

    with TestClient(app=app) as c:
        # Every revision was accepted; the highest one is the effective order.
        body = c.get(f"{SETTLEMENT}/orders/o1").json()
        assert body["revision"] == 41
        assert body["refunded_amount"] == 39
        assert body["net_amount"] == 961

        batches = c.get(f"{SETTLEMENT}/batches").json()["batches"]
        assert len(batches) == 20
        # Across all batches, every revision is counted exactly once and the
        # signed postings telescope to the current net amount.
        posted = 0
        for row in batches:
            for total in c.get(
                f"{SETTLEMENT}/batches/{row['batch_id']}"
            ).json()["totals"]:
                posted += total["signed_net_amount"]
        assert posted == 961


def test_racing_identical_replays_are_all_idempotent(tmp_path):
    client, app, _ = _make_client(tmp_path)
    with client:
        client.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        enable_ledger(client, ["alpha"], 3600)
        snapshot = _snapshot("o1", 1)

    def push():
        with TestClient(app=app) as c:
            return submit(c, snapshot).json()["status"]

    statuses = _run_concurrently([push for _ in range(10)], width=10)
    assert set(statuses) <= {"accepted", "unchanged"}
    assert statuses.count("accepted") == 1
    assert statuses.count("unchanged") == 9


def test_racing_same_number_different_content_at_most_one_wins(tmp_path):
    client, app, _ = _make_client(tmp_path)
    with client:
        client.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        enable_ledger(client, ["alpha"], 3600)

    def push(paid):
        with TestClient(app=app) as c:
            response = submit(c, _snapshot("o1", 1, paid=paid))
            return response.status_code

    statuses = _run_concurrently(
        [lambda: push(1000), lambda: push(2000)], width=2
    )
    assert sorted(statuses) == [200, 409]

    with TestClient(app=app) as c:
        body = c.get(f"{SETTLEMENT}/orders/o1").json()
        assert body["paid_amount"] in (1000, 2000)
        assert body["revision"] == 1


def test_racing_closes_with_the_same_batch_id_share_one_result(tmp_path):
    client, app, _ = _make_client(tmp_path)
    with client:
        client.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        enable_ledger(client, ["alpha"], 3600)
        submit(client, _snapshot("o1", 1))

    def push_close():
        with TestClient(app=app) as c:
            return close_batch(c, "same-id").json()

    payloads = _run_concurrently([push_close, push_close], width=2)
    assert payloads[0] == payloads[1]
    with TestClient(app=app) as c:
        batches = c.get(f"{SETTLEMENT}/batches").json()["batches"]
        assert [row["batch_id"] for row in batches] == ["same-id"]


def test_results_survive_service_restart(tmp_path):
    db_path = str(tmp_path / "restart.db")
    clock = Clock()
    first = create_app(db_path, clock=clock, admin_token="")
    with TestClient(first) as c:
        c.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        enable_ledger(c, ["alpha"], 3600, headers={})
        expose(c, "alpha", "u1")
        submit(c, _snapshot("o1", 1, paid=1000))
        delivered = close_batch(c, "b1", headers={}).json()

    # A brand-new process opens the same SQLite file.
    restarted_app = create_app(db_path, clock=clock, admin_token="")
    with TestClient(restarted_app) as c:
        config = c.get(f"{SETTLEMENT}/config").json()
        assert config["lookback_seconds"] == 3600
        assert config["experiment_keys"] == ["alpha"]
        # Re-enabling is still refused.
        refused = c.put(
            f"{SETTLEMENT}/config",
            json={"experiment_keys": ["alpha"], "lookback_seconds": 1},
        )
        assert refused.status_code == 409

        assert c.get(f"{SETTLEMENT}/orders/o1").json()["revision"] == 1
        assert c.get(f"{SETTLEMENT}/batches/b1").json() == delivered

        # The next batch continues the sequence and settles only the delta.
        submit(c, _snapshot("o1", 2, paid=1000, refunded=300))
        second = close_batch(c, "b2", headers={}).json()
        assert second["seq"] == 2
        assert second["totals"] == [
            {"experiment_key": "alpha", "version": "v1", "signed_net_amount": -300}
        ]
