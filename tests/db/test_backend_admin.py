"""Optional admin settings must persist as NULL so launch fallbacks work."""

import pytest
from sqlalchemy import select
from starlette.requests import Request

from app.db.admin import WorkflowAdmin
from app.db.backend_admin import BackendWorkflowSettingsAdmin, ComputeBackendAdmin
from app.db.models import BackendWorkflowSettings, ComputeBackend, Workflow
from app.services.compute_backends import resolve_backend_launch_config
from tests.datagen import (
    BackendWorkflowSettingsFactory,
    ComputeBackendFactory,
    WorkflowFactory,
)


@pytest.mark.parametrize("hook", ["before_create", "before_edit"])
@pytest.mark.parametrize("value", ["", " \t ", None, "/configured"])
async def test_optional_admin_settings_persist_as_null(test_db, persistent_models, hook, value):
    backend = ComputeBackendFactory.build(label=value, project_id=value)
    workflow = WorkflowFactory.build(ref_database=value)
    override = BackendWorkflowSettingsFactory.build(
        compute_backend=backend, workflow=workflow, config_path=value, ref_database_dir=value
    )
    request = Request({"type": "http"})
    for view, obj in (
        (ComputeBackendAdmin(ComputeBackend), backend),
        (WorkflowAdmin(Workflow), workflow),
        (BackendWorkflowSettingsAdmin(BackendWorkflowSettings), override),
    ):
        await getattr(view, hook)(request, {}, obj)
    test_db.add_all([backend, workflow, override])
    test_db.commit()
    expected = "/configured" if value == "/configured" else None
    assert test_db.execute(select(ComputeBackend.label, ComputeBackend.project_id)).one() == (
        expected,
        expected,
    )
    assert test_db.scalar(select(Workflow.ref_database)) == expected
    assert test_db.execute(
        select(BackendWorkflowSettings.config_path, BackendWorkflowSettings.ref_database_dir)
    ).one() == (expected, expected)


async def test_clearing_admin_overrides_restores_workflow_defaults(test_db, persistent_models):
    backend = ComputeBackendFactory.create_sync(
        enabled=True, project_id=None, repository_transfer="native", data_transfer="native"
    )
    workflow = WorkflowFactory.create_sync(
        config_path="/workflow.config", ref_database="/reference-db"
    )
    override = BackendWorkflowSettingsFactory.create_sync(
        compute_backend=backend,
        workflow=workflow,
        enabled=True,
        config_path="/old.config",
        ref_database_dir="/old-db",
    )
    override.config_path = ""
    override.ref_database_dir = " "
    await BackendWorkflowSettingsAdmin(BackendWorkflowSettings).before_edit(
        Request({"type": "http"}), {}, override
    )
    test_db.commit()
    config = resolve_backend_launch_config(test_db, backend, workflow)
    assert config.config_path == "/workflow.config"
    assert config.ref_database_dir == "/reference-db"
