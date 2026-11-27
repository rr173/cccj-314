"""Attribution selection: look-back window, recency, tie-break, immutability."""

from __future__ import annotations

import pytest

from conftest import claim, confirm, create_experiment
from settlement_helpers import enable_ledger, expose, submit

# Align the fake clock with the payment instants used below.
BASE_EPOCH = 1704067200.0  # 2024-01-01T00:00:00Z
PAID_AT = "2024-01-01T00:10:00+00:00"  # BASE + 600 s
PAID_AT_EPOCH = 1704067800
WINDOW_EDGE = "2024-01-01T00:00:00+00:00"  # exactly BASE


@pytest.fixture
def pay_clock(clock):
    clock.now = BASE_EPOCH
    return clock


def _order(visitor, *, order_id="o1", paid_at=PAID_AT, revision=1):
    return {
        "order_id": order_id,
        "revision": revision,
        "visitor_id": visitor,
        "paid_at": paid_at,
        "paid_amount": 1000,
        "refunded_amount": 0,
    }


def test_most_recent_confirmed_exposure_wins(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta", variants=("on", "off"))
    enable_ledger(client, ["alpha", "beta"], 3600)

    expose(client, "alpha", "u1")
    pay_clock.advance(120)
    beta_variant = expose(client, "beta", "u1")

    response = submit(client, _order("u1"))
    assert response.status_code == 200
    attribution = response.json()["attribution"]
    assert attribution["experiment_key"] == "beta"
    assert attribution["version"] == beta_variant


def test_inclusive_window_edges(client, pay_clock):
    create_experiment(client, "alpha")
    # Look-back of exactly 600 s; the exposure confirms at BASE (t = 0).
    enable_ledger(client, ["alpha"], 600)
    variant = expose(client, "alpha", "u1")

    # Payment exactly at the confirmation instant: inside (both ends inclusive).
    edge = submit(client, _order("u1", paid_at=WINDOW_EDGE)).json()
    assert edge["attribution"] is not None
    assert edge["attribution"]["version"] == variant

    # One microsecond before the confirmation instant: outside.
    before = submit(
        client,
        _order("u1", order_id="o2", paid_at="2023-12-31T23:59:59.999999+00:00"),
    ).json()
    assert before["attribution"] is None


def test_exposure_inside_window_attributes(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    result = submit(client, _order("u1")).json()
    assert result["attribution"]["version"] == variant


def test_exposure_older_than_window_does_not_attribute(client, pay_clock):
    create_experiment(client, "alpha")
    # Exposure at BASE, payment 2 hours later, look-back only one hour.
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")

    result = submit(
        client, _order("u1", paid_at="2024-01-01T02:00:00+00:00")
    ).json()
    assert result["attribution"] is None


def test_exposure_after_payment_never_attributes(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")  # confirmed at BASE

    # Payment 10 s before the exposure was confirmed.
    result = submit(
        client, _order("u1", paid_at="2023-12-31T23:59:50+00:00")
    ).json()
    assert result["attribution"] is None


def test_other_visitors_exposures_are_ignored(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "someone-else")

    result = submit(client, _order("u1")).json()
    assert result["attribution"] is None


def test_experiments_not_in_config_never_attribute(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "beta", "u1")

    result = submit(client, _order("u1")).json()
    assert result["attribution"] is None


def test_tie_on_confirmation_time_uses_smallest_experiment_key(client, pay_clock):
    create_experiment(client, "zeta")
    create_experiment(client, "alpha")
    enable_ledger(client, ["zeta", "alpha"], 3600)

    # Both exposures confirm at the same fake instant; no tags means no
    # mutual-exclusion conflict between them.
    zeta_token = claim(client, "zeta", "u1")["permit_token"]
    alpha_token = claim(client, "alpha", "u1")["permit_token"]
    confirm(client, "u1", zeta_token)
    confirm(client, "u1", alpha_token)

    result = submit(client, _order("u1")).json()
    assert result["attribution"]["experiment_key"] == "alpha"


def test_unconfirmed_permit_and_reservation_are_not_exposures(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    # A claim reserves a variant and issues a permit, but no confirmation.
    claim(client, "alpha", "u1")

    result = submit(client, _order("u1")).json()
    assert result["attribution"] is None


def test_paused_experiment_keeps_confirmed_exposure_eligible(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    client.post("/api/admin/experiments/alpha/pause")

    result = submit(client, _order("u1")).json()
    assert result["attribution"] is not None
    assert result["attribution"]["version"] == variant


def test_money_only_revision_keeps_attribution(client, pay_clock):
    create_experiment(client, "alpha")
    create_experiment(client, "beta")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    first = submit(client, _order("u1")).json()
    assert first["attribution"]["version"] == variant

    # A later exposure of another experiment does not rewrite the order.
    expose(client, "beta", "u1")
    revised = submit(
        client,
        {
            "order_id": "o1",
            "revision": 2,
            "visitor_id": "u1",
            "paid_at": PAID_AT,
            "paid_amount": 1000,
            "refunded_amount": 250,
        },
    ).json()
    assert revised["change"] == "amount"
    assert revised["net_amount"] == 750
    assert revised["attribution"]["version"] == variant


def test_money_only_revision_keeps_unattributed_state(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    # No exposure at all: unattributed.
    first = submit(client, _order("u1")).json()
    assert first["attribution"] is None

    revised = submit(
        client,
        {
            "order_id": "o1",
            "revision": 2,
            "visitor_id": "u1",
            "paid_at": PAID_AT,
            "paid_amount": 800,
            "refunded_amount": 0,
        },
    ).json()
    assert revised["attribution"] is None


def test_new_exposure_after_order_does_not_rewrite_it(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)

    first = submit(client, _order("u1")).json()
    assert first["attribution"] is None

    # Now the visitor gets a qualifying exposure.
    expose(client, "alpha", "u1")

    # A money-only revision still inherits the original "no attribution".
    revised = submit(
        client,
        {
            "order_id": "o1",
            "revision": 2,
            "visitor_id": "u1",
            "paid_at": PAID_AT,
            "paid_amount": 1000,
            "refunded_amount": 10,
        },
    ).json()
    assert revised["attribution"] is None


def test_identity_change_re_evaluates_attribution(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "known")

    first = submit(client, _order("unknown-visitor")).json()
    assert first["attribution"] is None

    revised = submit(
        client,
        {
            "order_id": "o1",
            "revision": 2,
            "visitor_id": "known",
            "paid_at": PAID_AT,
            "paid_amount": 1000,
            "refunded_amount": 0,
        },
    ).json()
    assert revised["change"] == "attribution_and_amount"
    assert revised["attribution"]["version"] == variant


def test_payment_time_change_re_evaluates_attribution(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    expose(client, "alpha", "u1")  # confirmed at BASE

    # Payment 10 s before the exposure existed: no attribution.
    first = submit(
        client, _order("u1", paid_at="2023-12-31T23:59:50+00:00")
    ).json()
    assert first["attribution"] is None

    # Moving the payment after the exposure re-evaluates and attributes.
    revised = submit(client, _order("u1", revision=2, paid_at=PAID_AT)).json()
    assert revised["attribution"] is not None


def test_timezone_offsets_are_normalized_to_the_same_instant(client, pay_clock):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 3600)
    variant = expose(client, "alpha", "u1")

    # 08:10:00+08:00 is the same instant as 00:10:00Z.
    result = submit(
        client, _order("u1", paid_at="2024-01-01T08:10:00+08:00")
    ).json()
    assert result["paid_at_us"] == PAID_AT_EPOCH * 1_000_000
    assert result["attribution"]["version"] == variant
