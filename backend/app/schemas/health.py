"""Schemas for health and readiness responses."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class ComponentStatuses(BaseModel):
    """Status summary of modular platform components."""

    api: Literal["ok"]
    mcp_server: str
    agent: str


class HealthResponse(BaseModel):
    """Liveness response for GET /health."""

    status: Literal["ok"]
    service: str
    version: str
    environment: str
    timestamp: datetime
    components: ComponentStatuses


class ReadinessResponse(BaseModel):
    """Readiness response for GET /health/ready."""

    status: Literal["ready", "not_ready"]
    service: str
    version: str
    database: Literal["reachable", "unreachable"]
    timestamp: datetime
