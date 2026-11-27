"""Identity merges must not rewrite revenue settlement attribution.

Orders keep the original visitor id they were submitted with; a merge changes
neither stored orders nor delivered batches.  Attribution of *new* order
revisions still follows the visitor id named in the order, while the
experiment and gift sides continue to treat the merged ids as one person.
"""

from __future__ import annotations

import datetime

from conftest import claim, confirm, create_experiment
from settlement_helpers import SETTLEMENT, close_batch, enable_ledger, submit


def _paid_at(clock, offset_seconds: int = 0) -> str:
    # Use the same fake clock the app stamps exposures with, so the
    # confirmation always lands inside the inclusive look-back window.
    moment = datetime.datetime.fromtimestamp(
        clock() - offset_seconds, tz=datetime.timezone.utc
    )
    return moment.isoformat()


def test_merge_keeps_order_visitor_and_attribution_and_batch_unchanged(open_app, clock):
    create_experiment(open_app, "alpha", variants=["v"], tags=[])
    permit = claim(open_app, "alpha", "anon")
    confirm(open_app, "anon", permit["permit_token"])
    enable_ledger(open_app, ["alpha"], lookback_seconds=3600)

    order_response = submit(
        open_app,
        {
            "order_id": "ord-1",
            "revision": 1,
            "visitor_id": "anon",
            "paid_at": _paid_at(clock),
            "paid_amount": 12500,
            "refunded_amount": 0,
        },
    )
    assert order_response.status_code == 200, order_response.text
    assert order_response.json()["attribution"]["version"] == "v"

    open_app.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
    )

    # The stored order still names the original visitor and keeps attribution.
    stored = open_app.get(f"{SETTLEMENT}/orders/ord-1").json()
    assert stored["visitor_id"] == "anon"
    assert stored["attribution"]["version"] == "v"

    # The closed batch settles the original, unmodified attribution.
    batch = close_batch(open_app, "batch-1").json()
    assert batch["totals"] == [
        {"experiment_key": "alpha", "version": "v", "signed_net_amount": 12500}
    ]

    # Re-closing the same batch is still idempotent and unchanged.
    replay = close_batch(open_app, "batch-1").json()
    assert replay["totals"] == batch["totals"]
    assert replay["seq"] == batch["seq"]


def test_new_order_after_merge_uses_the_order_visitor_for_attribution(open_app, clock):
    create_experiment(open_app, "alpha", variants=["v"], tags=[])
    # Only the anonymous id has a confirmed exposure; "login" does not.
    permit = claim(open_app, "alpha", "anon")
    confirm(open_app, "anon", permit["permit_token"])
    enable_ledger(open_app, ["alpha"], lookback_seconds=3600)
    open_app.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
    )

    # An order attributed to "login" finds no exposure *under that original
    # order visitor id*: settlement attribution is not rewritten by the merge.
    unattributed = submit(
        open_app,
        {
            "order_id": "ord-2",
            "revision": 1,
            "visitor_id": "login",
            "paid_at": _paid_at(clock),
            "paid_amount": 500,
            "refunded_amount": 0,
        },
    ).json()
    assert unattributed["attribution"] is None

    # An order still submitted under the original id keeps attributing.
    attributed = submit(
        open_app,
        {
            "order_id": "ord-3",
            "revision": 1,
            "visitor_id": "anon",
            "paid_at": _paid_at(clock),
            "paid_amount": 700,
            "refunded_amount": 0,
        },
    ).json()
    assert attributed["attribution"]["version"] == "v"


def test_delivered_batch_lines_are_not_rewritten_by_a_later_merge(open_app, clock):
    create_experiment(open_app, "alpha", variants=["v"], tags=[])
    permit = claim(open_app, "alpha", "anon")
    confirm(open_app, "anon", permit["permit_token"])
    enable_ledger(open_app, ["alpha"], lookback_seconds=3600)
    submit(
        open_app,
        {
            "order_id": "ord-4",
            "revision": 1,
            "visitor_id": "anon",
            "paid_at": _paid_at(clock),
            "paid_amount": 900,
            "refunded_amount": 0,
        },
    )
    first_batch = close_batch(open_app, "batch-before").json()

    open_app.post(
        "/api/admin/identities/merge",
        json={"source_visitor_id": "anon", "keep_visitor_id": "login"},
    )

    fetched = open_app.get(f"{SETTLEMENT}/batches/batch-before").json()
    assert fetched["lines"] == first_batch["lines"]
    assert fetched["totals"] == first_batch["totals"]
