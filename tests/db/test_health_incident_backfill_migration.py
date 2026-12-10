from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.util import load_python_file

from app.db.models.system_status import SystemStatusIncident
from tests.datagen import ComputeBackendFactory, SystemStatusIncidentFactory


@pytest.fixture
def backfill_migration():
    return load_python_file(
        str(Path(__file__).resolve().parents[2] / "alembic" / "versions"),
        "20261210_093203_backfill_legacy_health_incidents_to_gadi_8f68088926c3.py",
    )


def test_backfills_only_unassigned_compute_and_agent_incidents(
    test_db, persistent_models, backfill_migration
):
    gadi = ComputeBackendFactory.create_sync(name="gadi", enabled=False)
    setonix = ComputeBackendFactory.create_sync(name="setonix")
    now = datetime.now(UTC)
    expected_backends = {}
    for backend in (None, gadi, setonix):
        for component in ("seqera_compute_env", "seqera_tower_agent", "seqera_api", "other"):
            for closed in (False, True):
                incident = SystemStatusIncidentFactory.create_sync(
                    id=None,
                    backend=backend,
                    component=component,
                    status="degraded" if closed else "unhealthy",
                    started_at=now - timedelta(hours=2),
                    ended_at=now - timedelta(hours=1) if closed else None,
                    message=f"Original {component} diagnostic",
                )
                expected = backend.id if backend else None
                if backend is None and component in ("seqera_compute_env", "seqera_tower_agent"):
                    expected = gadi.id
                expected_backends[incident.id] = expected
    before = {
        row.id: (row.component, row.status, row.started_at, row.ended_at, row.message)
        for row in test_db.scalars(sa.select(SystemStatusIncident))
    }
    # The attribution is idempotent, including on an already populated multi-backend database.
    with Operations.context(MigrationContext.configure(test_db.connection())):
        backfill_migration.upgrade()
        backfill_migration.upgrade()
    test_db.expire_all()
    for row in test_db.scalars(sa.select(SystemStatusIncident)):
        assert row.backend_id == expected_backends[row.id]
        assert (row.component, row.status, row.started_at, row.ended_at, row.message) == before[
            row.id
        ]


@pytest.mark.parametrize("component", ["seqera_compute_env", "seqera_tower_agent"])
def test_missing_gadi_fails_without_changing_legacy_incidents(
    test_db, persistent_models, backfill_migration, component
):
    incident = SystemStatusIncidentFactory.create_sync(id=None, backend=None, component=component)
    with Operations.context(MigrationContext.configure(test_db.connection())):
        with pytest.raises(RuntimeError, match="Gadi backend is required"):
            backfill_migration.upgrade()
    test_db.refresh(incident)
    assert incident.backend_id is None


def test_missing_gadi_is_allowed_when_no_backfill_is_needed(
    test_db, persistent_models, backfill_migration
):
    incident = SystemStatusIncidentFactory.create_sync(
        id=None, backend=None, component="seqera_api"
    )
    with Operations.context(MigrationContext.configure(test_db.connection())):
        backfill_migration.upgrade()
    test_db.refresh(incident)
    assert incident.backend_id is None


def test_downgrade_preserves_gadi_attribution(test_db, persistent_models, backfill_migration):
    gadi = ComputeBackendFactory.create_sync(name="gadi")
    legacy = SystemStatusIncidentFactory.create_sync(
        id=None, backend=None, component="seqera_compute_env"
    )
    existing = SystemStatusIncidentFactory.create_sync(
        id=None, backend=gadi, component="seqera_tower_agent"
    )
    with Operations.context(MigrationContext.configure(test_db.connection())):
        backfill_migration.upgrade()
        backfill_migration.downgrade()
    test_db.expire_all()
    assert legacy.backend_id == gadi.id
    assert existing.backend_id == gadi.id
