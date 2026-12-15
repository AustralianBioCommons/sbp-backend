from datetime import UTC, datetime, timedelta

import pytest

from app.db.admin import require_admin_access
from app.schemas.health import COMPONENT_COMPUTE_ENV, COMPONENT_SEQERA_API, COMPONENT_TOWER_AGENT
from app.services import health
from tests.datagen import ComputeBackendFactory, SystemStatusIncidentFactory


@pytest.fixture
def incident_scopes(test_db, persistent_models):
    now = datetime.now(UTC)
    backends = {
        name: ComputeBackendFactory.create_sync(name=name, enabled=name == "gadi")
        for name in ("gadi", "setonix")
    }
    for name, component, start, end in [
        (None, COMPONENT_SEQERA_API, 1, 0.5),
        (None, COMPONENT_COMPUTE_ENV, 4, 3),
        ("gadi", COMPONENT_COMPUTE_ENV, 3, 1),
        ("gadi", COMPONENT_COMPUTE_ENV, 2, 0.5),
        ("setonix", COMPONENT_COMPUTE_ENV, 2, 1),
        ("setonix", COMPONENT_TOWER_AGENT, 0.25, None),
        ("gadi", COMPONENT_COMPUTE_ENV, 31, 30),
    ]:
        SystemStatusIncidentFactory.create_sync(
            backend=backends[name] if name else None,
            component=component,
            status="unhealthy",
            started_at=now - timedelta(hours=start),
            ended_at=now - timedelta(hours=end) if end is not None else None,
            message=f"{name or 'unassigned'} {component}",
        )
    return now, backends


@pytest.mark.parametrize("scope", ["system", "seqera_api", "gadi", "setonix"])
def test_incident_queries_filter_scope_and_keep_window_and_component_filters(
    test_db, incident_scopes, scope
):
    now, backends = incident_scopes
    selected = backends[scope] if scope in backends else scope
    incidents = health.get_incidents(
        test_db, since=now - timedelta(hours=4), until=now, scope=selected
    )
    expected_count = {"system": 6, "seqera_api": 1, "gadi": 2, "setonix": 2}[scope]
    assert len(incidents) == expected_count
    if scope in backends:
        assert {incident.backend_id for incident in incidents} == {backends[scope].id}
    elif scope == "seqera_api":
        assert incidents[0].backend_id is None
        assert incidents[0].component == COMPONENT_SEQERA_API
    filtered = health.get_incidents(
        test_db,
        since=now - timedelta(hours=4),
        until=now,
        scope=selected,
        component=COMPONENT_COMPUTE_ENV,
    )
    assert len(filtered) == {"system": 4, "seqera_api": 0, "gadi": 2, "setonix": 1}[scope]


@pytest.mark.parametrize("scope", ["system", "seqera_api", "gadi", "setonix"])
def test_history_endpoint_groups_by_backend_and_component(client, incident_scopes, scope):
    _, backends = incident_scopes
    client.app.dependency_overrides[require_admin_access] = lambda: {"sub": "auth0|admin"}
    response = client.get(f"/admin/api/system-status/history?hours=4&scope={scope}")
    assert response.status_code == 200, response.text
    body = response.json()
    groups = {
        (group.get("backend", {}).get("name"), group["name"]): group for group in body["components"]
    }
    expected = {
        (None, COMPONENT_SEQERA_API),
        (None, COMPONENT_COMPUTE_ENV),
        ("gadi", COMPONENT_COMPUTE_ENV),
        ("setonix", COMPONENT_COMPUTE_ENV),
        ("setonix", COMPONENT_TOWER_AGENT),
    }
    if scope == "seqera_api":
        expected = {(None, COMPONENT_SEQERA_API)}
    elif scope in backends:
        expected = {key for key in expected if key[0] == scope}
        assert body["backend"] == {"id": str(backends[scope].id), "name": scope}
    assert set(groups) == expected
    assert len(body["components"]) == len(expected)
    for (backend_name, component), group in groups.items():
        if backend_name is not None:
            assert group["backend"]["id"] == str(backends[backend_name].id)
        if backend_name == "gadi":
            assert group["summary"]["incidentCount"] == 2
            assert group["summary"]["downtimeSeconds"] == pytest.approx(9000, rel=0.001)
            assert group["summary"]["uptimePercent"] == pytest.approx(37.5, abs=0.01)
        if (backend_name, component) == ("setonix", COMPONENT_COMPUTE_ENV):
            assert group["summary"]["downtimeSeconds"] == pytest.approx(3600, rel=0.001)
        if component == COMPONENT_TOWER_AGENT:
            assert group["incidents"][0]["endedAt"] is None
    filtered = client.get(
        f"/admin/api/system-status/history?hours=4&scope={scope}&component={COMPONENT_COMPUTE_ENV}"
    )
    assert filtered.status_code == 200
    assert (
        len(filtered.json()["components"])
        == {"system": 3, "seqera_api": 0, "gadi": 1, "setonix": 1}[scope]
    )


def test_empty_backend_history_retains_identity(client, persistent_models):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=False)
    client.app.dependency_overrides[require_admin_access] = lambda: {"sub": "auth0|admin"}
    response = client.get("/admin/api/system-status/history?scope=setonix")
    assert response.status_code == 200
    assert response.json()["backend"] == {"id": str(backend.id), "name": "setonix"}
    assert response.json()["components"] == []


@pytest.mark.parametrize("scope, expected_status", [("setonix", 404), ("invalid", 422)])
def test_history_scope_must_identify_a_configured_backend(client, scope, expected_status):
    client.app.dependency_overrides[require_admin_access] = lambda: {"sub": "auth0|admin"}
    assert (
        client.get(f"/admin/api/system-status/history?scope={scope}").status_code == expected_status
    )


def test_downtime_union_clips_nested_overlapping_and_ongoing_incidents():
    now = datetime.now(UTC)
    incidents = [
        SystemStatusIncidentFactory.build(
            component=COMPONENT_COMPUTE_ENV,
            status="unhealthy",
            started_at=(now - timedelta(minutes=start)).replace(tzinfo=None),
            ended_at=(
                (now - timedelta(minutes=end)).replace(tzinfo=None) if end is not None else None
            ),
        )
        for start, end in [(120, 45), (55, 50), (50, 30), (10, None), (5, 0)]
    ]
    response = health.to_downtime_response(
        list(reversed(incidents)), since=now - timedelta(hours=1), until=now, hours=1
    )
    summary = response.components[0].summary
    assert summary.incidentCount == 5
    assert summary.downtimeSeconds == 40 * 60
    assert summary.uptimePercent == 33.33
