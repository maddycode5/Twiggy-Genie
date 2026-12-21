"""Shared pytest fixtures for Twiggy Genie."""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client() -> TestClient:
    """Return a FastAPI TestClient wired to the app."""
    return TestClient(app)
