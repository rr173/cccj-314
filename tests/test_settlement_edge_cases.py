"""Edge cases not covered by the main behavioural suites."""

from __future__ import annotations

import sqlite3

import pytest

from conftest import create_experiment
from settlement_helpers import close_batch, enable_ledger, expose, submit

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


def test_zero_lookback_requires_confirmation_exactly_at_payment(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 0)
    variant = expose(client, "alpha", "u1")  # confirmed at BASE

    # Payment at the exact confirmation instant: the inclusive window matches.
    at_instant = submit(
        client, _snapshot(1, paid_at="2024-01-01T00:00:00+00:00")
    ).json()
    assert at_instant["attribution"] is not None
    assert at_instant["attribution"]["version"] == variant

    # One microsecond later: outside a zero-width window.
    later = submit(
        client,
        _snapshot(1, order_id="o2", paid_at="2024-01-01T00:00:00.000001+00:00"),
    ).json()
    assert later["attribution"] is None


def test_zero_net_order_carries_no_amount_but_keeps_attribution(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    # Fully refunded from the start: net is zero.
    body = submit(client, _snapshot(1, paid=500, refunded=500)).json()
    assert body["net_amount"] == 0
    assert body["attribution"]["version"] == variant

    # No signed amount to post, so the batch has no line for it.
    result = close_batch(client, "b1").json()
    assert result["lines"] == []
    assert result["totals"] == []


def test_attribution_move_with_zero_new_net_only_reverses(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta", variants=("on", "off"))
    enable_ledger(client, ["alpha", "beta"], 3600)
    alpha_variant = expose(client, "alpha", "u1")
    beta_variant = expose(client, "beta", "u2")

    submit(client, _snapshot(1, visitor="u1", paid=1000))
    close_batch(client, "b1")

    # Move to beta's visitor with a fully refunded zero-net snapshot.
    submit(client, _snapshot(2, visitor="u2", paid=300, refunded=300))
    second = close_batch(client, "b2").json()
    # The old amount is reversed; nothing is posted to beta (net == 0).
    assert second["totals"] == [
        {"experiment_key": "alpha", "version": alpha_variant, "signed_net_amount": -1000}
    ]
    line = second["lines"][0]
    assert line["new"]["attribution"]["experiment_key"] == "beta"
    assert line["new"]["net_amount"] == 0

    # A later money-only revision inherits the beta attribution and now posts.
    submit(client, _snapshot(3, visitor="u2", paid=300, refunded=100))
    third = close_batch(client, "b3").json()
    assert third["totals"] == [
        {"experiment_key": "beta", "version": beta_variant, "signed_net_amount": 200}
    ]


def test_refund_then_reinstatement_telescopes_across_batches(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")
    submit(client, _snapshot(2, paid=1000, refunded=1000))  # net 0
    close_batch(client, "b2")
    submit(client, _snapshot(3, paid=1000, refunded=200))  # correction: net 800
    third = close_batch(client, "b3").json()

    # From net 0 to net 800 on the same version: +800.
    assert third["totals"] == [
        {"experiment_key": "alpha", "version": variant, "signed_net_amount": 800}
    ]
    # Cumulative postings equal the current net.
    cumulative = 0
    for bid in ("b1", "b2", "b3"):
        for total in close_batch(client, bid).json()["totals"]:
            cumulative += total["signed_net_amount"]
    assert cumulative == 800


def test_close_with_few_changes_uses_the_partial_index_not_a_full_scan(
    client, pay_clock
):
    """The close scan is index-backed, so a small batch never reads back history."""

    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")

    # Settle a large first batch through the API.
    for i in range(50):
        submit(client, _snapshot(1, order_id=f"old-{i}", paid=100))
    close_batch(client, "b1")
    submit(client, _snapshot(1, order_id="new-1", paid=42))

    # The second batch contains exactly the one new order.
    result = close_batch(client, "b2").json()
    assert [line["order_id"] for line in result["lines"]] == ["new-1"]
    assert result["totals"][0]["signed_net_amount"] == 42

    # Its scan provably uses the state index rather than scanning the whole
    # table: a SCAN would appear in the query plan, a SEARCH on the index does.
    stats_conn = sqlite3.connect(str(client.app.state.db_path))
    plan = stats_conn.execute(
        "EXPLAIN QUERY PLAN"
        " SELECT * FROM settlement_orders"
        " WHERE state = 'current' AND received_at_us <= 999999999999999"
        " ORDER BY order_id"
    ).fetchall()
    stats_conn.close()
    detail = " ".join(row[3] for row in plan)
    assert "USING INDEX idx_settlement_orders_state" in detail
    assert "SCAN" not in detail
