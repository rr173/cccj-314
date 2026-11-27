"""Order snapshot revision semantics and input validation."""

from __future__ import annotations

import pytest

from conftest import create_experiment, error_code
from settlement_helpers import close_batch, enable_ledger, order, submit

PAID_AT = "2024-01-01T00:10:00+00:00"


@pytest.fixture
def pay_clock(clock):
    clock.now = 1704067200.0
    return clock


def _snapshot(revision, *, order_id="o1", visitor="u1", paid=1000, refunded=0, paid_at=PAID_AT):
    return {
        "order_id": order_id,
        "revision": revision,
        "visitor_id": visitor,
        "paid_at": paid_at,
        "paid_amount": paid,
        "refunded_amount": refunded,
    }


def test_orders_rejected_before_ledger_is_enabled(client, pay_clock):
    create_experiment(client, "alpha")
    response = submit(client, _snapshot(1))
    assert response.status_code == 409
    assert error_code(response) == "settlement_not_configured"


def test_first_revision_is_accepted_and_queryable(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    response = submit(client, _snapshot(1))
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "accepted"
    assert body["change"] == "created"
    assert body["revision"] == 1
    assert body["net_amount"] == 1000
    assert body["state"] == "current"

    fetched = order(client, "o1")
    assert fetched.status_code == 200
    assert fetched.json()["revision"] == 1


def test_identical_replay_of_current_revision_changes_nothing(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(1))
    replay = submit(client, _snapshot(1))
    assert replay.status_code == 200
    body = replay.json()
    assert body["status"] == "unchanged"
    assert body["change"] == "none"


def test_same_revision_with_different_content_is_rejected(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(1, paid=1000))
    conflicting = submit(client, _snapshot(1, paid=999))
    assert conflicting.status_code == 409
    assert error_code(conflicting) == "revision_conflict"
    assert conflicting.json()["error"]["details"] == {"order_id": "o1", "revision": 1}

    # The original content remains the effective revision.
    assert order(client, "o1").json()["paid_amount"] == 1000


def test_same_revision_conflict_is_detected_after_settlement(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    submit(client, _snapshot(1))
    close = close_batch(client, "b1")
    assert close.status_code == 200

    # Re-sending revision 1 with different content must still be rejected.
    conflicting = submit(client, _snapshot(1, paid=999))
    assert conflicting.status_code == 409
    assert error_code(conflicting) == "revision_conflict"

    # The settled revision keeps its original content.
    fetched = order(client, "o1").json()
    assert fetched["paid_amount"] == 1000
    assert fetched["state"] == "settled"


def test_revisions_may_skip_numbers(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    body = submit(client, _snapshot(7)).json()
    assert body["status"] == "accepted"
    assert order(client, "o1").json()["revision"] == 7


def test_stale_revision_never_changes_state(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(5, paid=1000))
    stale = submit(client, _snapshot(2, paid=1))
    assert stale.status_code == 200
    body = stale.json()
    assert body["status"] == "ignored_stale"
    assert body["change"] == "none"
    # The response still describes the current effective revision.
    assert body["revision"] == 5
    assert body["paid_amount"] == 1000
    assert order(client, "o1").json()["revision"] == 5


def test_stale_revision_after_settlement_does_not_add_a_current_row(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(2, paid=1000))
    close_batch(client, "b1")

    stale = submit(client, _snapshot(1, paid=1))
    assert stale.json()["status"] == "ignored_stale"
    fetched = order(client, "o1").json()
    assert fetched["revision"] == 2
    # The stale snapshot was not inserted as a new effective revision and the
    # existing settled row keeps its original content.
    assert fetched["state"] == "settled"
    assert fetched["paid_amount"] == 1000

    # A genuinely new revision still flows normally afterwards.
    newer = submit(client, _snapshot(3, paid=1000, refunded=5))
    assert newer.json()["status"] == "accepted"
    assert order(client, "o1").json()["revision"] == 3


def test_new_revision_after_settlement_becomes_current(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")

    corrected = submit(client, _snapshot(2, paid=1000, refunded=300))
    assert corrected.json()["status"] == "accepted"
    body = order(client, "o1").json()
    assert body["revision"] == 2
    assert body["state"] == "current"
    assert body["net_amount"] == 700


def test_unknown_order_read_returns_not_found(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    response = order(client, "never-seen")
    assert response.status_code == 404
    assert error_code(response) == "not_found"


def test_unattributed_order_is_still_remembered(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    # Visitor has no exposure: no attribution, but the revision is stored.
    submit(client, _snapshot(1, visitor="ghost"))
    body = order(client, "o1").json()
    assert body["attribution"] is None
    assert body["revision"] == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"revision": 0, "visitor_id": "u1", "paid_at": PAID_AT, "paid_amount": 1, "refunded_amount": 0},
        {"revision": -1, "visitor_id": "u1", "paid_at": PAID_AT, "paid_amount": 1, "refunded_amount": 0},
        {"revision": 1, "visitor_id": "u1", "paid_at": PAID_AT, "paid_amount": -1, "refunded_amount": 0},
        {"revision": 1, "visitor_id": "u1", "paid_at": PAID_AT, "paid_amount": 10, "refunded_amount": 11},
        {"revision": 1, "visitor_id": "u1", "paid_at": "2024-01-01T00:10:00", "paid_amount": 10, "refunded_amount": 0},
        {"revision": 1, "visitor_id": "u1", "paid_at": PAID_AT, "paid_amount": True, "refunded_amount": 0},
    ],
)
def test_invalid_snapshots_are_rejected(client, pay_clock, payload):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    payload = {"order_id": "o1", **payload}
    response = submit(client, payload)
    assert response.status_code == 422
    assert error_code(response) == "validation_error"


def test_extra_fields_are_rejected(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    payload = _snapshot(1)
    payload["currency"] = "USD"
    response = submit(client, payload)
    assert response.status_code == 422


def test_boolean_revision_is_rejected(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    response = submit(client, _snapshot(True))
    assert response.status_code == 422
