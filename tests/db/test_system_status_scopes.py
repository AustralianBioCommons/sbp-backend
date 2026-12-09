from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file
from sqlalchemy.exc import IntegrityError

from app.db.models.system_status import SystemStatusCache, SystemStatusIncident
from app.schemas.backend import ComputeBackendName
from app.schemas.health import COMPONENT_COMPUTE_ENV, HealthBackend, SystemStatus
from tests.datagen import (
    ComputeBackendFactory,
    SystemStatusCacheFactory,
    SystemStatusIncidentFactory,
)


def test_scoped_cache_payloads_coexist_with_legacy_payload(test_db, persistent_models):
    now = datetime.now(UTC)
    gadi = ComputeBackendFactory.create_sync(name=ComputeBackendName.GADI)
    setonix = ComputeBackendFactory.create_sync(name=ComputeBackendName.SETONIX)
    observations = [
        ("system_status", None, "healthy"),
        (SystemStatusCache.key_for_backend(), None, "healthy"),
        (SystemStatusCache.key_for_backend(gadi.id), gadi, "unhealthy"),
        (SystemStatusCache.key_for_backend(setonix.id), setonix, "healthy"),
    ]
    for key, backend, status in observations:
        payload = {"overall_status": status, "checked_at": now.isoformat(), "components": []}
        if backend is not None:
            payload["backend"] = {"id": str(backend.id), "name": backend.name}
        SystemStatusCacheFactory.create_sync(
            key=key,
            payload=payload,
            checked_at=now,
            expires_at=now + timedelta(minutes=5),
            updated_at=now,
        )
    test_db.expire_all()
    for key, backend, status in observations:
        cached = test_db.get(SystemStatusCache, key).get_status()
        assert cached.overall_status == status
        assert cached.backend == (
            HealthBackend(id=backend.id, name=backend.name) if backend else None
        )
        assert SystemStatus.model_validate_json(cached.model_dump_json()) == cached


def test_incidents_can_be_attributed_to_distinct_backends(test_db, persistent_models):
    gadi = ComputeBackendFactory.create_sync(name=ComputeBackendName.GADI)
    setonix = ComputeBackendFactory.create_sync(name=ComputeBackendName.SETONIX)
    for backend in (None, gadi, setonix):
        SystemStatusIncidentFactory.create_sync(
            backend_id=backend.id if backend else None,
            component=COMPONENT_COMPUTE_ENV,
            status="unhealthy",
        )
    test_db.expire_all()
    for backend in (None, gadi, setonix):
        incident = test_db.scalar(
            sa.select(SystemStatusIncident).where(
                SystemStatusIncident.backend_id == (backend.id if backend else None)
            )
        )
        assert incident is not None
        assert incident.backend == backend


def test_closing_disabled_backend_incidents_preserves_other_history(test_db, persistent_models):
    enabled = ComputeBackendFactory.create_sync(name="gadi", enabled=True)
    disabled = ComputeBackendFactory.create_sync(name="setonix", enabled=False)
    now = datetime.now(UTC)
    closed_at = now - timedelta(hours=1)
    closed = SystemStatusIncidentFactory.create_sync(
        backend=disabled,
        status="unhealthy",
        started_at=now - timedelta(hours=2),
        ended_at=closed_at,
    )
    open_incidents = [
        SystemStatusIncidentFactory.create_sync(
            backend=backend,
            component=component,
            status=status,
            message="original diagnostic",
            started_at=now - timedelta(minutes=30),
            ended_at=None,
        )
        for backend, component, status in [
            (None, "seqera_api", "unhealthy"),
            (enabled, "seqera_compute_env", "unhealthy"),
            (enabled, "seqera_tower_agent", "unhealthy"),
            (disabled, "seqera_compute_env", "degraded"),
            (disabled, "seqera_tower_agent", "unhealthy"),
        ]
    ]
    original_states = {incident.id: incident.status for incident in open_incidents}
    SystemStatusIncident.close_for_disabled_backends(test_db, ended_at=now)
    test_db.commit()
    for incident in open_incidents:
        test_db.refresh(incident)
        assert incident.status == original_states[incident.id]
        assert incident.message == "original diagnostic"
        if incident.backend_id == disabled.id:
            assert incident.ended_at.replace(tzinfo=UTC) == now
        else:
            assert incident.ended_at is None
    test_db.refresh(closed)
    assert closed.ended_at.replace(tzinfo=UTC) == closed_at
    SystemStatusIncident.close_for_disabled_backends(test_db, ended_at=now + timedelta(minutes=5))
    test_db.commit()
    for incident in open_incidents:
        if incident.backend_id == disabled.id:
            test_db.refresh(incident)
            assert incident.ended_at.replace(tzinfo=UTC) == now


@pytest.mark.parametrize("invalid_reference", [False, True])
def test_incident_foreign_key_preserves_backend_attribution(
    test_db, persistent_models, invalid_reference
):
    test_db.execute(sa.text("PRAGMA foreign_keys=ON"))
    backend = ComputeBackendFactory.create_sync(name=ComputeBackendName.SETONIX)
    if invalid_reference:
        with pytest.raises(IntegrityError):
            SystemStatusIncidentFactory.create_sync(backend_id=uuid4())
    else:
        SystemStatusIncidentFactory.create_sync(backend_id=backend.id)
        with pytest.raises(IntegrityError):
            test_db.delete(backend)
            test_db.flush()
    test_db.rollback()


def test_incident_scope_migration_preserves_legacy_data_and_roundtrips(
    test_db, persistent_models, monkeypatch
):
    connection = test_db.connection()
    monkeypatch.setitem(connection.dialect.ischema_names, "UUID", sa.UUID)
    SystemStatusIncident.__table__.drop(connection)
    legacy = sa.Table(
        "system_status_incidents",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("component", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("message", sa.Text),
        sa.Index("ix_system_status_incidents_component_started_at", "component", "started_at"),
    )
    legacy.create(connection)
    now = datetime.now(UTC)
    connection.execute(
        legacy.insert().values(
            id=1,
            component=COMPONENT_COMPUTE_ENV,
            status="unhealthy",
            started_at=now,
            message="Existing outage",
        )
    )
    test_db.add(
        SystemStatusCacheFactory.build(
            key="system_status",
            payload={"legacy": True},
            checked_at=now,
            expires_at=now + timedelta(minutes=5),
            updated_at=now,
        )
    )
    test_db.flush()
    migration = load_python_file(
        str(Path(__file__).resolve().parents[2] / "alembic" / "versions"),
        "20261209_100000_scope_health_incidents_by_backend_c7d4e9a126b0.py",
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
    inspector = sa.inspect(connection)
    assert "backend_id" in {column["name"] for column in inspector.get_columns(legacy.name)}
    assert any(
        index["column_names"] == ["backend_id", "component", "started_at"]
        for index in inspector.get_indexes(legacy.name)
    )
    foreign_key = inspector.get_foreign_keys(legacy.name)[0]
    assert foreign_key["referred_table"] == "compute_backend"
    assert foreign_key["options"]["ondelete"] == "RESTRICT"
    incident = test_db.get(SystemStatusIncident, 1)
    assert incident.backend_id is None
    assert incident.message == "Existing outage"
    assert test_db.get(SystemStatusCache, "system_status").payload == {"legacy": True}
    backend = ComputeBackendFactory.build(name=ComputeBackendName.SETONIX)
    incident.backend = backend
    test_db.flush()
    test_db.expire(incident)
    assert incident.backend_id == backend.id
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()
    assert "backend_id" not in {
        column["name"] for column in sa.inspect(connection).get_columns(legacy.name)
    }
    assert connection.execute(sa.select(legacy.c.message)).scalar_one() == "Existing outage"
