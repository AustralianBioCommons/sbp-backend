from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.schemas.health import (
    AgentHealthResponse,
    ComponentsHealthResponse,
    HealthBackend,
    SystemStatusAdminResponse,
    SystemStatusDowntimeResponse,
    SystemStatusResponse,
)


@pytest.mark.parametrize(
    "schema",
    [
        AgentHealthResponse,
        ComponentsHealthResponse,
        SystemStatusResponse,
        SystemStatusAdminResponse,
        SystemStatusDowntimeResponse,
    ],
)
def test_health_responses_accept_legacy_and_backend_scoped_payloads(schema):
    now = datetime.now(UTC).isoformat()
    payload = {
        "status": "healthy",
        "overallStatus": "healthy",
        "checkedAt": now,
        "components": [],
        "windowHours": 24,
        "since": now,
        "until": now,
    }
    legacy = schema.model_validate(payload)
    assert legacy.backend is None
    assert "backend" not in legacy.model_dump(mode="json")
    backend = HealthBackend(id=uuid4(), name="setonix")
    payload["backend"] = backend.model_dump(mode="json")
    response = schema.model_validate(payload)
    assert response.backend == backend
    assert schema.model_validate_json(response.model_dump_json()).backend == backend
