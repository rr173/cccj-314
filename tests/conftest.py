from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient  # noqa: E402

from experiment_gate.main import create_app  # noqa: E402


class FakeClock:
    """Deterministic wall clock so permit expiry is testable without sleeping."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "gate.db")


@pytest.fixture
def app(db_path, clock):
    return create_app(db_path, clock=clock, admin_token="test-admin-token")


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def open_app(db_path, clock):
    """App without admin authentication, for tests that are not about auth."""

    application = create_app(db_path, clock=clock, admin_token="")
    with TestClient(application) as test_client:
        yield test_client


ADMIN_HEADERS = {"X-Admin-Token": "test-admin-token"}


def create_experiment(
    client: TestClient,
    key: str,
    *,
    variants=("control", "treatment"),
    tags=(),
    headers=ADMIN_HEADERS,
) -> dict:
    response = client.post(
        "/api/admin/experiments",
        json={"key": key, "variants": list(variants), "tags": list(tags)},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def claim(client: TestClient, key: str, visitor_id: str, ttl_seconds=None) -> dict:
    payload = {"visitor_id": visitor_id}
    if ttl_seconds is not None:
        payload["ttl_seconds"] = ttl_seconds
    response = client.post(f"/api/experiments/{key}/claim", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def confirm(client: TestClient, visitor_id: str, token: str) -> dict:
    response = client.post(
        "/api/confirm", json={"visitor_id": visitor_id, "permit_token": token}
    )
    assert response.status_code == 200, response.text
    return response.json()


def error_code(response) -> str:
    return response.json()["error"]["code"]
