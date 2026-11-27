"""Ledger configuration: enable exactly once, never modify."""

from __future__ import annotations

from conftest import ADMIN_HEADERS, create_experiment, error_code
from settlement_helpers import SETTLEMENT, enable_ledger


def test_enable_returns_configuration_and_is_readable(client):
    create_experiment(client, "alpha")
    create_experiment(client, "beta", variants=("on", "off"))

    result = enable_ledger(client, ["beta", "alpha"], 1800)

    assert result["lookback_seconds"] == 1800
    # Keys come back in canonical order.
    assert result["experiment_keys"] == ["alpha", "beta"]
    assert result["enabled_at"].endswith("Z")

    fetched = client.get(f"{SETTLEMENT}/config", headers=ADMIN_HEADERS).json()
    assert fetched == result


def test_configuration_is_immutable(client):
    create_experiment(client, "alpha")
    enable_ledger(client, ["alpha"], 1800)

    response = client.put(
        f"{SETTLEMENT}/config",
        json={"experiment_keys": ["alpha"], "lookback_seconds": 9999},
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 409
    assert error_code(response) == "settlement_already_configured"

    # POST alias is refused the same way.
    response = client.post(
        f"{SETTLEMENT}/config",
        json={"experiment_keys": ["alpha"], "lookback_seconds": 9999},
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 409


def test_unknown_experiment_cannot_be_configured(client):
    create_experiment(client, "alpha")
    response = client.put(
        f"{SETTLEMENT}/config",
        json={"experiment_keys": ["alpha", "ghost"], "lookback_seconds": 60},
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 404
    assert response.json()["error"]["details"]["experiment_key"] == "ghost"
    # Nothing was created.
    assert client.get(f"{SETTLEMENT}/config", headers=ADMIN_HEADERS).status_code == 404


def test_config_validation(client):
    create_experiment(client, "alpha")

    for payload in (
        {"experiment_keys": [], "lookback_seconds": 60},
        {"experiment_keys": ["alpha", "alpha"], "lookback_seconds": 60},
        {"experiment_keys": ["alpha"], "lookback_seconds": -1},
        {"experiment_keys": ["alpha"]},
    ):
        response = client.put(
            f"{SETTLEMENT}/config", json=payload, headers=ADMIN_HEADERS
        )
        assert response.status_code == 422, payload


def test_requires_admin_token_when_configured(db_path, clock):
    from fastapi.testclient import TestClient

    from experiment_gate.main import create_app

    application = create_app(db_path, clock=clock, admin_token="test-admin-token")
    with TestClient(application) as unauthenticated:
        unauthenticated.post(
            "/api/admin/experiments",
            json={"key": "alpha", "variants": ["v1"], "tags": []},
        )
        response = unauthenticated.put(
            f"{SETTLEMENT}/config",
            json={"experiment_keys": ["alpha"], "lookback_seconds": 60},
        )
        assert response.status_code == 401
        assert error_code(response) == "unauthorized"


def test_open_app_allows_settlement_without_token(open_app):
    create_experiment(open_app, "alpha", headers={})
    response = open_app.put(
        f"{SETTLEMENT}/config",
        json={"experiment_keys": ["alpha"], "lookback_seconds": 60},
    )
    assert response.status_code == 200
