"""Backend configuration precedence and preparation integration."""

import shlex
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.backend import ComputeBackendName, DataTransferMode, RepositoryTransferMode
from app.schemas.workflows.shared import WorkflowFormData, WorkflowLaunchForm, WorkflowUserDetails
from app.services.compute_backends import (
    resolve_backend_launch_config,
    validate_backend_launch_config,
)
from app.services.launch_payloads import BACKEND_LAUNCH_CONFIG
from app.services.launch_payloads import BackendLaunchConfig as ExecutorScriptConfig
from app.services.proteindj_executor import prepare_proteindj_workflow
from app.services.proteinfold_executor import prepare_proteinfold_workflow
from app.services.seqera_errors import WorkflowLaunchError
from app.services.wisps_executor import prepare_wisps_workflow
from app.services.workflow_repo_staging import RepositoryPreparation
from tests.datagen import (
    AppUserFactory,
    BackendWorkflowSettingsFactory,
    ComputeBackendFactory,
    WorkflowFactory,
    WorkflowRepoStatusFactory,
    WorkflowRunFactory,
)


@pytest.fixture
def backend_context(test_db, persistent_models, mock_globus_settings, monkeypatch):
    for field, value in mock_globus_settings.model_dump().items():
        monkeypatch.setenv(f"TEST_GLOBUS_{field.upper()}", str(value))
    backend = ComputeBackendFactory.create_sync(
        name=ComputeBackendName.GADI,
        enabled=True,
        env_prefix="TEST_",
        seqera_workspace_id="backend-workspace",
        seqera_compute_env_id="backend-env",
        base_work_dir="/backend/work",
        project_id="backend-project",
    )
    workflow = WorkflowFactory.create_sync(config_path="/global.config", ref_database="/global/db")
    return backend, workflow


@pytest.mark.parametrize(
    "values, expected",
    [
        (None, ("/global.config", "/global/db")),
        ({"config_path": None, "ref_database_dir": None}, ("/global.config", "/global/db")),
        (
            {"config_path": "/custom.config", "ref_database_dir": None},
            ("/custom.config", "/global/db"),
        ),
        ({"config_path": None, "ref_database_dir": "/custom/db"}, ("/global.config", "/custom/db")),
        (
            {"config_path": "/custom.config", "ref_database_dir": "/custom/db"},
            ("/custom.config", "/custom/db"),
        ),
    ],
)
def test_resolves_overrides_per_field(test_db, backend_context, values, expected):
    backend, workflow = backend_context
    if values is not None:
        BackendWorkflowSettingsFactory.create_sync(
            compute_backend=backend, workflow=workflow, enabled=True, **values
        )
    config = resolve_backend_launch_config(test_db, backend, workflow)
    assert (config.config_path, config.ref_database_dir) == expected
    assert config.workspace_id == "backend-workspace"
    assert config.compute_env_id == "backend-env"
    assert config.base_work_dir == "/backend/work"
    assert config.project_id == "backend-project"
    assert workflow.config_path == "/global.config"
    assert workflow.ref_database == "/global/db"


def test_other_workflow_override_is_ignored(test_db, backend_context):
    backend, workflow = backend_context
    other = WorkflowFactory.create_sync()
    BackendWorkflowSettingsFactory.create_sync(
        compute_backend=backend,
        workflow=other,
        enabled=False,
    )
    assert resolve_backend_launch_config(test_db, backend, workflow).config_path == "/global.config"


@pytest.mark.parametrize("field", ["seqera_workspace_id", "seqera_compute_env_id", "base_work_dir"])
def test_empty_backend_config_rejected(test_db, backend_context, field):
    backend, workflow = backend_context
    setattr(backend, field, "   ")
    with pytest.raises(ValidationError):
        resolve_backend_launch_config(test_db, backend, workflow)


@pytest.mark.parametrize("field", ["config_path", "ref_database_dir"])
def test_empty_override_does_not_fall_back(test_db, backend_context, field):
    backend, workflow = backend_context
    BackendWorkflowSettingsFactory.create_sync(
        compute_backend=backend,
        workflow=workflow,
        enabled=True,
        **({"config_path": None, "ref_database_dir": None} | {field: ""}),
    )
    with pytest.raises(ValidationError):
        resolve_backend_launch_config(test_db, backend, workflow)


@pytest.mark.parametrize("disabled", ["backend", "workflow"])
def test_disabled_config_rejected(test_db, backend_context, disabled):
    backend, workflow = backend_context
    if disabled == "backend":
        backend.enabled = False
    else:
        BackendWorkflowSettingsFactory.create_sync(
            compute_backend=backend,
            workflow=workflow,
            enabled=False,
        )
    with pytest.raises(ValueError, match="disabled"):
        resolve_backend_launch_config(test_db, backend, workflow)


def test_run_backend_mismatch_rejected(test_db, backend_context):
    backend, workflow = backend_context
    config = resolve_backend_launch_config(test_db, backend, workflow)
    run = WorkflowRunFactory.build(backend_id=uuid4(), workflow_id=workflow.id)
    with pytest.raises(WorkflowLaunchError, match="does not match"):
        validate_backend_launch_config(run, backend, config)


@pytest.mark.parametrize("data_mode", list(DataTransferMode))
@pytest.mark.parametrize(
    "name, default_modules",
    [
        (ComputeBackendName.GADI, ["singularity", "nextflow/25.10.4"]),
        (ComputeBackendName.SETONIX, ["singularity/4.3.5", "nextflow/25.10.4"]),
    ],
)
@pytest.mark.parametrize("override_script_config", [False, True])
@pytest.mark.parametrize("repo_mode", list(RepositoryTransferMode))
@pytest.mark.parametrize(
    "workflow_name, prepare",
    [
        ("single-prediction", prepare_proteinfold_workflow),
        ("de-novo-design", prepare_proteindj_workflow),
        ("interaction-screening", prepare_wisps_workflow),
    ],
)
async def test_preparation_uses_backend_config(
    test_db,
    backend_context,
    mock_settings,
    tmp_path,
    monkeypatch,
    name,
    default_modules,
    override_script_config,
    repo_mode,
    data_mode,
    workflow_name,
    prepare,
):
    backend, workflow = backend_context
    modules = ["custom/module"] if override_script_config else default_modules
    offline = (name == ComputeBackendName.GADI) != override_script_config
    if override_script_config:
        monkeypatch.setitem(
            BACKEND_LAUNCH_CONFIG, name, ExecutorScriptConfig(offline=offline, module_loads=modules)
        )
    backend.name = name
    backend.repository_transfer = repo_mode
    backend.data_transfer = data_mode
    workflow.name = workflow_name
    workflow.prerun_script_path = None
    WorkflowRepoStatusFactory.create_sync(
        workflow=workflow,
        compute_backend=backend,
        location="/checkout/owner/repo",
        status="completed",
    )
    custom_config = tmp_path / "backend.config"
    custom_config.write_text("// backend-specific configuration\n")
    BackendWorkflowSettingsFactory.create_sync(
        compute_backend=backend,
        workflow=workflow,
        enabled=True,
        config_path=str(custom_config),
        ref_database_dir="/backend/db with spaces",
    )
    monkeypatch.setenv("TEST_GLOBUS_OUTPUT_DIR", "/backend/output")
    monkeypatch.setenv("TEST_GLOBUS_INPUT_DIR", "/backend/input")
    config = resolve_backend_launch_config(test_db, backend, workflow)
    run = WorkflowRunFactory.create_sync(
        workflow=workflow,
        backend=backend,
        owner=AppUserFactory.create_sync(),
        work_dir=f"{config.base_work_dir}/run-id",
    )
    tool = "rfdiffusion" if workflow_name == "de-novo-design" else "boltz"
    form = WorkflowLaunchForm(workflow=workflow_name, tool=tool, runName="backend-test")
    form_data = WorkflowFormData(
        workflow=workflow_name,
        tool=tool,
        starting_pdb="s3://bucket/input.pdb",
        target_hotspot_residues="A20",
        number_of_final_designs=1,
        min_length=100,
        max_length=150,
    )
    kwargs = (
        {}
        if workflow_name == "de-novo-design"
        else {
            "staged_input_location": (
                "s3://test-s3-bucket/inputs/sheet.csv"
                if data_mode == DataTransferMode.NATIVE
                else "/backend/input/sheet.csv"
            )
        }
    )
    job = await prepare(
        form,
        settings=mock_settings,
        db_session=test_db,
        workflow_run=run,
        pipeline=workflow.repo_url,
        backend=backend,
        launch_config=config,
        repository=RepositoryPreparation(
            repo_mode,
            "/checkout/owner/repo" if repo_mode == RepositoryTransferMode.GLOBUS else None,
            True,
        ),
        output_id=str(run.id),
        form_data=form_data,
        user_details=WorkflowUserDetails(user_email="test@example.com", ip_address="1.2.3.4"),
        **kwargs,
    )
    assert job.status == "staging"
    assert job.repository_transfer == repo_mode
    assert job.repository_ready is True
    assert job.repository_location == (
        "/checkout/owner/repo" if repo_mode == RepositoryTransferMode.GLOBUS else None
    )
    assert job.next_attempt_at is not None
    payload = job.launch_payload
    assert payload["workspaceId"] == "backend-workspace"
    assert payload["computeEnvId"] == "backend-env"
    assert payload["workDir"] == "/backend/work/run-id"
    if data_mode == DataTransferMode.NATIVE:
        assert f"s3://test-s3-bucket/{run.id}" in payload["paramsText"]
    else:
        assert "/backend/output/" in payload["paramsText"]
    assert "// backend-specific configuration" in payload["configText"]
    assert ("clusterOptions" in payload["configText"]) == (name == ComputeBackendName.GADI)
    assert [
        line for line in payload["preRunScript"].splitlines() if line.startswith("module load ")
    ] == [f"module load {module}" for module in modules]
    assert ("NXF_OFFLINE" in payload["preRunScript"]) == offline
    assert ("NXF_ASSETS" in payload["preRunScript"]) == (
        offline and repo_mode == RepositoryTransferMode.GLOBUS
    )
    if workflow_name != "de-novo-design":
        assert shlex.quote("/backend/db with spaces") in payload["preRunScript"]
        if name == ComputeBackendName.GADI:
            assert "-P backend-project" in payload["configText"]
    elif data_mode == DataTransferMode.GLOBUS:
        assert "/backend/input/" in payload["paramsText"]
    else:
        assert "s3://bucket/input.pdb" in payload["paramsText"]


@pytest.mark.parametrize("repo_mode", list(RepositoryTransferMode))
def test_native_data_movement_does_not_require_globus(
    test_db, backend_context, mock_settings, repo_mode
):
    backend, workflow = backend_context
    backend.data_transfer = DataTransferMode.NATIVE
    backend.repository_transfer = repo_mode
    config = resolve_backend_launch_config(test_db, backend, workflow)
    from app.services.data_movement import DataMovement

    movement = DataMovement(config.data_transfer, mock_settings, config.globus)
    assert (
        movement.output_location("native-run", workflow.name)
        == f"s3://{mock_settings.aws.s3_bucket}/native-run"
    )


def test_new_unflushed_run_uses_relationship_ids(test_db, backend_context):
    backend, workflow = backend_context
    config = resolve_backend_launch_config(test_db, backend, workflow)
    run = WorkflowRunFactory.build(
        backend=backend,
        workflow=workflow,
        backend_id=None,
        workflow_id=None,
        work_dir="/backend/work/new",
    )
    assert run.backend_id is None
    assert run.workflow_id is None
    validate_backend_launch_config(run, backend, config)
