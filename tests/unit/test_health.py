"""Smoke tests for Phase 1 health and readiness endpoints."""

from fastapi.testclient import TestClient


def test_health_endpoint_returns_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"] == "twiggy-genie-api"
    assert payload["version"] == "0.1.0"
    assert payload["components"]["api"] == "ok"
    assert "timestamp" in payload


def test_readiness_endpoint_reports_database_status(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr("app.api.routes.health.check_database_connection", lambda: True)
    ok_response = client.get("/health/ready")
    assert ok_response.status_code == 200
    assert ok_response.json()["status"] == "ready"
    assert ok_response.json()["database"] == "reachable"

    monkeypatch.setattr("app.api.routes.health.check_database_connection", lambda: False)
    fail_response = client.get("/health/ready")
    assert fail_response.status_code == 503
    assert fail_response.json()["status"] == "not_ready"
    assert fail_response.json()["database"] == "unreachable"
