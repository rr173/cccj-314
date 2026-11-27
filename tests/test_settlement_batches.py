"""Close batches: signed differences, reversals, idempotency and empty batches."""

from __future__ import annotations

import pytest

from conftest import ADMIN_HEADERS, create_experiment
from settlement_helpers import (
    batch,
    close_batch,
    enable_ledger,
    expose,
    order,
    submit,
)

PAID_AT = "2024-01-01T00:10:00+00:00"


@pytest.fixture
def pay_clock(clock):
    clock.now = 1704067200.0
    return clock


def _snapshot(
    revision,
    *,
    order_id="o1",
    visitor="u1",
    paid=1000,
    refunded=0,
    paid_at=PAID_AT,
):
    return {
        "order_id": order_id,
        "revision": revision,
        "visitor_id": visitor,
        "paid_at": paid_at,
        "paid_amount": paid,
        "refunded_amount": refunded,
    }


def _totals(payload):
    return {(t["experiment_key"], t["version"]): t["signed_net_amount"] for t in payload["totals"]}


def test_first_batch_posts_full_attributed_net_and_ignores_unattributed(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta", variants=("on", "off"))
    enable_ledger(client, ["alpha", "beta"], 3600)
    alpha_variant = expose(client, "alpha", "u1")
    beta_variant = expose(client, "beta", "u2")

    submit(client, _snapshot(1, order_id="a", visitor="u1", paid=1000))
    submit(client, _snapshot(1, order_id="b", visitor="u2", paid=500))
    submit(client, _snapshot(1, order_id="c", visitor="ghost", paid=700))

    result = close_batch(client, "b1").json()
    assert result["seq"] == 1
    assert _totals(result) == {
        ("alpha", alpha_variant): 1000,
        ("beta", beta_variant): 500,
    }
    # Only the two attributed, non-zero orders appear as lines.
    assert {line["order_id"] for line in result["lines"]} == {"a", "b"}
    for line in result["lines"]:
        assert line["old"] is None
        assert {entry["signed_net_amount"] for entry in line["entries"]}


def test_same_version_refund_posts_only_the_net_change(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    first = close_batch(client, "b1").json()
    assert _totals(first) == {("alpha", variant): 1000}

    # Partial refund: net falls 1000 -> 600.
    submit(client, _snapshot(2, paid=1000, refunded=400))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {("alpha", variant): -400}
    line = second["lines"][0]
    assert line["old"]["net_amount"] == 1000
    assert line["new"]["net_amount"] == 600
    assert line["entries"] == [
        {"experiment_key": "alpha", "version": variant, "signed_net_amount": -400}
    ]


def test_full_refund_to_zero_posts_negative_delta(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")
    submit(client, _snapshot(2, paid=1000, refunded=1000))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {("alpha", variant): -1000}


def test_attribution_move_reverses_old_and_posts_new(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta", variants=("on", "off"))
    enable_ledger(client, ["alpha", "beta"], 3600)
    alpha_variant = expose(client, "alpha", "u1")
    beta_variant = expose(client, "beta", "u2")

    submit(client, _snapshot(1, visitor="u1", paid=1000))
    first = close_batch(client, "b1").json()
    assert _totals(first) == {("alpha", alpha_variant): 1000}

    # Revision changes the paying visitor: attribution moves alpha -> beta.
    submit(client, _snapshot(2, visitor="u2", paid=1000, refunded=200))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {
        ("alpha", alpha_variant): -1000,
        ("beta", beta_variant): 800,
    }
    line = second["lines"][0]
    assert [e["signed_net_amount"] for e in line["entries"]] == [-1000, 800]


def test_move_to_unattributed_only_reverses(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")

    submit(client, _snapshot(2, visitor="ghost", paid=1000))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {("alpha", variant): -1000}
    assert second["lines"][0]["new"]["attribution"] is None


def test_move_from_unattributed_posts_full_amount(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "known")

    submit(client, _snapshot(1, visitor="ghost", paid=1000))
    first = close_batch(client, "b1")
    assert first.json()["lines"] == []

    submit(client, _snapshot(2, visitor="known", paid=1000))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {("alpha", variant): 1000}
    assert second["lines"][0]["old"]["attribution"] is None


def test_zero_delta_same_version_produces_no_line(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")
    # A content-identical effective state (e.g. replay-equivalent revision
    # after a no-op edit) settles with no difference.
    submit(
        client,
        _snapshot(2, paid=1000, refunded=0, paid_at=PAID_AT),
    )
    second = close_batch(client, "b2").json()
    assert second["lines"] == []
    assert second["totals"] == []


def test_unattributed_corrections_never_enter_the_ledger(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    submit(client, _snapshot(1, visitor="ghost", paid=500))
    close_batch(client, "b1")
    submit(client, _snapshot(2, visitor="ghost", paid=500, refunded=499))
    second = close_batch(client, "b2").json()
    assert second["lines"] == []
    assert second["totals"] == []


def test_empty_batch_is_allowed(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    result = close_batch(client, "empty-1")
    assert result.status_code == 200
    body = result.json()
    assert body["lines"] == []
    assert body["totals"] == []
    assert body["seq"] == 1


def test_batch_id_retry_returns_the_original_result(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")
    submit(client, _snapshot(1, paid=1000))

    first = close_batch(client, "dup").json()
    retry = close_batch(client, "dup").json()
    assert retry == first
    assert batch(client, "dup").json() == first


def test_batch_query_for_unknown_id_is_not_found(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    response = batch(client, "nope")
    assert response.status_code == 404


def test_delivered_batches_are_never_rewritten(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    first = close_batch(client, "b1").json()

    # A later full refund changes the next batch only; b1 stays as delivered.
    submit(client, _snapshot(2, paid=1000, refunded=1000))
    second = close_batch(client, "b2").json()
    assert _totals(second) == {("alpha", variant): -1000}

    delivered = batch(client, "b1").json()
    assert delivered == first
    assert _totals(delivered) == {("alpha", variant): 1000}


def test_batch_sequence_and_listing(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    close_batch(client, "b1")
    submit(client, _snapshot(1))
    close_batch(client, "b2")
    close_batch(client, "b3")

    listing = client.get(
        "/api/admin/settlement/batches", headers=ADMIN_HEADERS
    ).json()["batches"]
    assert [row["batch_id"] for row in listing] == ["b1", "b2", "b3"]
    assert [row["seq"] for row in listing] == [1, 2, 3]
    # Watermarks form a contiguous, monotonic chain.
    for earlier, later in zip(listing, listing[1:]):
        assert later["previous_watermark_us"] == earlier["watermark_us"]
        assert later["watermark_us"] >= earlier["watermark_us"]


def test_close_without_configuration_is_conflict(client, pay_clock):
    create_experiment(client, "alpha")
    response = close_batch(client, "b1")
    assert response.status_code == 409


def test_closed_orders_remember_their_batch(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    submit(client, _snapshot(1))
    close_batch(client, "b1")
    body = order(client, "o1").json()
    assert body["state"] == "settled"
    assert body["settled"] is True
    assert body["settled_batch_id"] == "b1"


def test_cumulative_signed_amounts_equal_current_attributed_net(client, pay_clock):
    """Invariant check: sum of every posting equals the current net per version."""

    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    submit(client, _snapshot(1, paid=1000))
    close_batch(client, "b1")
    submit(client, _snapshot(2, paid=1000, refunded=400))
    close_batch(client, "b2")
    submit(client, _snapshot(3, visitor="ghost", paid=600))
    close_batch(client, "b3")
    submit(client, _snapshot(4, visitor="u1", paid=900, refunded=0))
    final = close_batch(client, "b4").json()

    posted = 0
    for bid in ("b1", "b2", "b3", "b4"):
        for total in batch(client, bid).json()["totals"]:
            posted += total["signed_net_amount"]
    # 1000 - 400 - 600 + 900 == 900, the current attributed net.
    assert posted == 900
    assert final["totals"] == [
        {"experiment_key": "alpha", "version": variant, "signed_net_amount": 900}
    ]
