"""Shared helpers for settlement tests."""

from __future__ import annotations

from conftest import ADMIN_HEADERS, claim, confirm

SETTLEMENT = "/api/admin/settlement"


def enable_ledger(client, experiment_keys, lookback_seconds, *, headers=ADMIN_HEADERS):
    response = client.put(
        f"{SETTLEMENT}/config",
        json={
            "experiment_keys": list(experiment_keys),
            "lookback_seconds": lookback_seconds,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    return response.json()


def expose(client, experiment_key, visitor_id):
    """Claim and confirm an exposure, returning the confirmed variant."""

    permit = claim(client, experiment_key, visitor_id)
    result = confirm(client, visitor_id, permit["permit_token"])
    return result["variant"]


def submit(client, payload, *, headers=ADMIN_HEADERS):
    return client.post(f"{SETTLEMENT}/orders", json=payload, headers=headers)


def close_batch(client, batch_id, *, headers=ADMIN_HEADERS):
    return client.post(
        f"{SETTLEMENT}/batches/close", json={"batch_id": batch_id}, headers=headers
    )


def order(client, order_id, *, headers=ADMIN_HEADERS):
    return client.get(f"{SETTLEMENT}/orders/{order_id}", headers=headers)


def batch(client, batch_id, *, headers=ADMIN_HEADERS):
    return client.get(f"{SETTLEMENT}/batches/{batch_id}", headers=headers)
