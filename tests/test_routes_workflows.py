"""Tests for workflow routes."""

from __future__ import annotations

from unittest.mock import call, patch
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import ComputeBackend, QueuedJob
from app.db.models.backends import BackendSelectionSettings
from app.db.models.core import AppUser, DataTransfer, RunInput, RunMetric, Workflow, WorkflowRun
from app.routes.dependencies import get_current_user_id, get_db
from app.schemas.backend import (
    BackendSelectionMethod,
    ComputeBackendName,
    DataTransferMode,
    RepositoryTransferMode,
)
from app.services.fasta_validation import ProteinFastaValidator
from app.services.s3 import S3ConfigurationError, S3ServiceError, S3UploadResult
from app.services.seqera_errors import WorkflowLaunchError
from tests.datagen import (
    BackendSelectionSettingsFactory,
    BackendWorkflowSettingsFactory,
    ComputeBackendFactory,
    WorkflowFactory,
)

ROLES_CLAIM = "https://biocommons.org.au/roles"
WORKFLOW_ROLE = "biocommons/group/sbp_workflow_execution"


@pytest.fixture(autouse=True)
def backend_selection_settings(persistent_models, monkeypatch, mock_globus_settings):
    for prefix in ("GADI_", "SETONIX_"):
        for field, value in mock_globus_settings.model_dump().items():
            monkeypatch.setenv(f"{prefix}GLOBUS_{field.upper()}", str(value))
    return BackendSelectionSettingsFactory.create_sync(
        selection_method=BackendSelectionMethod.RANDOM,
    )


def _mock_samplesheet_staging(mock_read_csv, mock_upload_csv, field_name: str, s3_uri: str):
    """Configure read_csv_from_s3/upload_csv_to_s3 mocks for the samplesheet-file
    staging step (_stage_referenced_samplesheet_file), so a launch reaches its
    executor instead of hitting real S3 for the referenced starting_pdb/fasta file."""
    mock_read_csv.return_value = [{field_name: s3_uri}]
    mock_upload_csv.return_value = S3UploadResult(
        success=True, file_key="inputs/samplesheets/corrected.csv", bucket="test-bucket"
    )


IS_QUERY_URI = "s3://test-s3-bucket/input/20260101_120000_wisps-run_query.fasta"
IS_TARGET_URI = "s3://test-s3-bucket/input/20260101_120000_wisps-run_target.fasta"
IS_FORM_DATA = {
    "workflow": "interaction-screening",
    "tool": "boltz",
    "queryFastaS3Uri": IS_QUERY_URI,
    "targetFastaS3Uri": IS_TARGET_URI,
}


def _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows):
    """Configure the two-row (query/target) samplesheet that
    _stage_interaction_screening_fastas reads, rewrites and re-uploads."""
    mock_read_csv.side_effect = lambda *_a, **_k: [
        {"id": "query", "sequence": IS_QUERY_URI, "group": "g1", "type": "protein"},
        {"id": "target", "sequence": IS_TARGET_URI, "group": "g2", "type": "protein"},
    ]
    mock_upload_rows.return_value = S3UploadResult(
        success=True, file_key="inputs/samplesheets/corrected.csv", bucket="test-s3-bucket"
    )


async def _queue_job_for_route_prepare(form, **kwargs):
    repository = kwargs["repository"]
    return QueuedJob.create_for_launch(
        kwargs["db_session"],
        workflow_run=kwargs["workflow_run"],
        launch_payload={"runName": form.runName},
        repository_mode=repository.mode,
        repository_location=repository.location,
        repository_ready=repository.ready,
    )


@pytest.fixture
def role_check_client(test_engine, default_backend):
    """Test client with auth bypassed but require_workflow_execution_role active."""
    from app.main import create_app

    application = create_app()
    user_id = UUID("22222222-2222-2222-2222-222222222222")

    from sqlalchemy.orm import sessionmaker

    SessionLocal = sessionmaker(
        bind=test_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    setup_session = SessionLocal()
    setup_session.merge(default_backend)
    if not setup_session.get(AppUser, user_id):
        setup_session.add(
            AppUser(
                id=user_id,
                auth0_user_id="auth0|role-test",
                name="Role User",
                email="role@example.com",
            )
        )
    setup_session.add(
        Workflow(
            id=uuid4(),
            name="de-novo-design",
            tool="bindcraft",
            description="Test workflow",
            repo_url="https://github.com/test/repo",
            default_revision="dev",
            config_path="/some/proteindj.config",
        )
    )
    setup_session.commit()
    setup_session.close()

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    application.dependency_overrides[get_db] = _get_db
    application.dependency_overrides[get_current_user_id] = lambda: user_id
    with TestClient(application) as c:
        yield c


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
@pytest.mark.parametrize("backend_name", list(ComputeBackendName))
@pytest.mark.parametrize("selection_method", list(BackendSelectionMethod))
def test_launch_success_without_dataset(
    mock_prepare,
    client: TestClient,
    test_engine,
    test_db,
    default_backend,
    backend_selection_settings,
    backend_name,
    selection_method,
):
    """Test successful workflow launch without dataset."""
    backend_selection_settings.selection_method = selection_method
    selected_backend = default_backend
    if backend_name != ComputeBackendName.GADI:
        workflow = test_db.scalar(select(Workflow).where(Workflow.name == "de-novo-design"))
        BackendWorkflowSettingsFactory.create_sync(
            compute_backend=default_backend,
            workflow=workflow,
            enabled=False,
        )
        backend_selection_settings.last_selected_id = default_backend.id
        selected_backend = ComputeBackendFactory.create_sync(name=backend_name, enabled=True)
    test_db.commit()
    selected_backend_id = selected_backend.id

    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/pdb/target.pdb",
        "formData": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "id": "s1",
            "binder_name": "PDL1",
            "starting_pdb": "s3://test-bucket/pdb/target.pdb",
            "max_trajectories": 20,
        },
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["message"] == "Workflow queued successfully"
    assert data["status"] == "staging"
    assert "submitTime" in data
    launch_form_arg = mock_prepare.call_args.args[0]
    assert launch_form_arg.tool == "bindcraft"
    assert mock_prepare.call_args.kwargs["pipeline"] == "https://github.com/test/repo"
    assert mock_prepare.call_args.kwargs["revision"] == "dev"
    assert mock_prepare.call_args.kwargs["output_id"] == data["runId"]

    with Session(test_engine) as db:
        created_run = db.execute(
            select(
                WorkflowRun.id,
                WorkflowRun.backend_id,
                WorkflowRun.seqera_run_id,
                WorkflowRun.run_name,
                WorkflowRun.binder_name,
                WorkflowRun.sample_id,
                WorkflowRun.submitted_form_data,
                WorkflowRun.submission_timestamp,
            ).where(WorkflowRun.id == UUID(data["runId"]))
        ).first()
        assert created_run is not None
        assert created_run.backend_id == selected_backend_id
        if selection_method == BackendSelectionMethod.CYCLE:
            selection_settings = BackendSelectionSettings.current_settings(db)
            assert selection_settings.last_selected_id == selected_backend_id
            assert selection_settings.last_selected_at is not None
        assert created_run.seqera_run_id is None
        assert created_run.run_name == "test-run"
        assert created_run.binder_name == "PDL1"
        assert created_run.sample_id == "s1"
        # submitted_form_data may include Pydantic default fields; check that all
        # submitted fields are present rather than exact equality.
        for key, value in payload["formData"].items():
            assert created_run.submitted_form_data[key] == value
        assert created_run.submission_timestamp is not None
        metric = db.execute(
            select(RunMetric).where(RunMetric.run_id == created_run.id)
        ).scalar_one()
        assert metric.final_design_count == 20
        queued_job = db.scalar(select(QueuedJob).where(QueuedJob.workflow_run_id == created_run.id))
        assert queued_job is not None
        assert queued_job.status == "staging"

        # ProteinDJ (both tools) stages its own PDB inside prepare_proteindj_workflow,
        # which is mocked here - so the generic launch route must not also create a
        # DataTransfer for it.
        transfer_count = db.scalar(
            select(func.count())
            .select_from(DataTransfer)
            .where(DataTransfer.workflow_run_id == created_run.id)
        )
        assert transfer_count == 0


@patch("app.routes.workflows.prepare_proteindj_workflow")
def test_launch_queue_preparation_configuration_error(
    mock_prepare, client: TestClient, test_engine, default_backend
):
    """Local queue payload configuration errors should return 500."""
    mock_prepare.side_effect = WorkflowLaunchError("Missing output identifier for workflow launch")

    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "de-novo-design", "tool": "bindcraft"},
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 500
    assert "output identifier" in response.json()["detail"]
    with Session(test_engine) as db:
        count = db.scalar(
            select(func.count()).select_from(WorkflowRun).where(WorkflowRun.run_name == "test-run")
        )
        assert count == 0


@patch("app.routes.workflows.prepare_proteindj_workflow")
def test_launch_queue_preparation_error(
    mock_prepare, client: TestClient, test_engine, default_backend
):
    """Unexpected queue preparation errors are returned as local queue failures."""
    mock_prepare.side_effect = RuntimeError("could not build queue payload")

    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "de-novo-design", "tool": "bindcraft"},
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to queue local workflow run."
    with Session(test_engine) as db:
        count = db.scalar(
            select(func.count()).select_from(WorkflowRun).where(WorkflowRun.run_name == "test-run")
        )
        assert count == 0


def test_launch_de_novo_design_tool_mismatch_returns_500(client: TestClient):
    """de-novo-design is matched on tool; an unconfigured tool for it is a 500."""
    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "rfdiffusion",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "de-novo-design", "tool": "rfdiffusion"},
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 500
    assert "rfdiffusion" in response.json()["detail"]


def _add_rfdiffusion_workflow(test_engine):
    """Helper to add a de-novo-design/rfdiffusion workflow row to the test DB."""
    with Session(test_engine) as db:
        existing = db.scalar(
            select(Workflow).where(
                Workflow.name == "de-novo-design", Workflow.tool == "rfdiffusion"
            )
        )
        if not existing:
            db.add(
                Workflow(
                    id=uuid4(),
                    name="de-novo-design",
                    tool="rfdiffusion",
                    description="ProteinDJ workflow",
                    repo_url="https://github.com/test/proteindj",
                    default_revision="dev",
                    config_path="/some/proteindj.config",
                )
            )
            db.commit()


@patch(
    "app.routes.workflows.prepare_proteindj_workflow",
    side_effect=_queue_job_for_route_prepare,
)
def test_launch_de_novo_design_rfdiffusion_routes_to_proteindj(
    mock_prepare_proteindj, client: TestClient, test_engine, default_backend
):
    """tool='rfdiffusion' on de-novo-design must dispatch to the proteindj executor."""
    _add_rfdiffusion_workflow(test_engine)

    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "rfdiffusion",
            "runName": "rfd-run-1",
        },
        "s3InputKey": "inputs/pdb/target.pdb",
        "formData": {"workflow": "de-novo-design", "tool": "rfdiffusion"},
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "staging"
    mock_prepare_proteindj.assert_called_once()
    assert (
        mock_prepare_proteindj.call_args.kwargs["pipeline"] == "https://github.com/test/proteindj"
    )
    assert mock_prepare_proteindj.call_args.kwargs["output_id"] == data["runId"]
    # rfdiffusion's s3InputKey is the starting PDB's own URI (no samplesheet exists
    # for it), and prepare_proteindj_workflow stages that file itself - so the
    # generic launch flow must not also create a DataTransfer for it here.
    with Session(test_engine) as db:
        transfer_count = db.scalar(
            select(func.count())
            .select_from(DataTransfer)
            .where(DataTransfer.workflow_run_id == UUID(data["runId"]))
        )
        assert transfer_count == 0


def test_launch_invalid_payload(client: TestClient):
    """Test launch with invalid payload."""
    payload = {
        "launch": {},
        "unknownField": "not allowed",
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 422  # Validation error


def test_launch_rejects_missing_s3_input_key(client: TestClient):
    """s3InputKey is required; omitting it must return 422."""
    payload = {
        "launch": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "runName": "test-run",
        },
        "formData": {"workflow": "de-novo-design", "tool": "bindcraft"},
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 422


def test_cancel_workflow_endpoint_removed(client: TestClient):
    """Cancel endpoint is intentionally removed from jobs API."""
    response = client.post("/api/workflows/run_123/cancel")
    assert response.status_code == 404


def test_launch_rejects_workflow_not_in_db(client: TestClient):
    """A valid workflow name with no DB entry returns 500 not configured."""
    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "interaction-screening", "tool": "boltz"},
    }

    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 500
    assert "not configured" in response.json()["detail"]


def test_launch_rejects_invalid_workflow_schema(client: TestClient):
    """An unknown workflow name that fails schema validation returns 422."""
    payload = {
        "launch": {
            "workflow": "unknown-workflow",
            "tool": "bindcraft",
            "runName": "test-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "unknown-workflow", "tool": "bindcraft"},
    }

    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 422


def test_get_logs_success(client: TestClient):
    """Test successful log retrieval."""
    response = client.get("/api/workflows/run_123/logs")

    assert response.status_code == 200
    data = response.json()
    assert "entries" in data
    assert "truncated" in data
    assert "pending" in data
    assert isinstance(data["entries"], list)


def test_get_details_success(client: TestClient):
    """Test successful details retrieval."""
    response = client.get("/api/workflows/run_123/details")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "run_123"
    assert "status" in data
    assert "runName" in data


def test_list_runs_placeholder(client: TestClient):
    """List runs currently returns an empty placeholder response."""
    response = client.get(
        "/api/workflows/runs", params={"status": "RUNNING", "limit": 10, "offset": 5}
    )

    assert response.status_code == 200
    data = response.json()
    assert data["runs"] == []
    assert data["total"] == 0
    assert data["limit"] == 10
    assert data["offset"] == 5


# =============================================================================
# Tests for _extract_form_id()
# =============================================================================


def _form_data(**extra):
    from app.schemas.workflows.shared import WorkflowFormData

    return WorkflowFormData(workflow="de-novo-design", tool="bindcraft", **extra)


def test_extract_form_id_none_input():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(None) is None


def test_extract_form_id_not_workflowformdata():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id("not a WorkflowFormData") is None  # type: ignore[arg-type]
    assert _extract_sample_id(42) is None  # type: ignore[arg-type]


def test_extract_form_id_missing_keys():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data()) is None


def test_extract_form_id_empty_string_value():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data(samplesheetId=" ", id="  ", sample_id="")) is None


def test_extract_form_id_prefers_sample_id():
    from app.routes.workflows import _extract_sample_id

    assert (
        _extract_sample_id(
            _form_data(sample_id="sample-001", samplesheetId="sample-sheet-001", id="id-001")
        )
        == "sample-001"
    )


def test_extract_form_id_uses_id_key():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data(id="sample_001")) == "sample_001"


def test_extract_form_id_falls_back_to_sample_id():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data(sample_id="s_002")) == "s_002"


def test_extract_form_id_falls_back_to_samplesheet_id():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data(samplesheetId="sheet-002")) == "sheet-002"


def test_extract_form_id_strips_whitespace():
    from app.routes.workflows import _extract_sample_id

    assert _extract_sample_id(_form_data(id="  s1  ")) == "s1"


# =============================================================================
# Tests for _extract_binder_name()
# =============================================================================


def test_extract_binder_name_none_input():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name(None) is None


def test_extract_binder_name_not_workflowformdata():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name("not a WorkflowFormData") is None  # type: ignore[arg-type]


def test_extract_binder_name_missing_key():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name(_form_data()) is None


def test_extract_binder_name_blank_value():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name(_form_data(binder_name="  ")) is None


def test_extract_binder_name_valid():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name(_form_data(binder_name="PDL1")) == "PDL1"


def test_extract_binder_name_strips_whitespace():
    from app.routes.workflows import _extract_binder_name

    assert _extract_binder_name(_form_data(binder_name="  CTLA4  ")) == "CTLA4"


# =============================================================================
# Tests for _extract_final_design_count()
# =============================================================================


def test_extract_final_design_count_none_input():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(None) is None


def test_extract_final_design_count_not_workflowformdata():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count("not a WorkflowFormData") is None  # type: ignore[arg-type]


def test_extract_final_design_count_missing_key():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data()) is None


def test_extract_final_design_count_invalid_string():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories="not_a_number")) is None


def test_extract_final_design_count_negative():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories=-5)) is None


def test_extract_final_design_count_zero():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories=0)) is None


def test_extract_final_design_count_valid():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories=10)) == 10


def test_extract_final_design_count_one():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories=1)) == 1


def test_extract_final_design_count_string_number():
    from app.routes.workflows import _extract_final_design_count

    assert _extract_final_design_count(_form_data(max_trajectories="25")) == 25


# =============================================================================
# Tests for proteinfold launch path
# =============================================================================


def _add_proteinfold_workflow(test_engine):
    """Helper to add a single-prediction workflow to the test DB."""
    with Session(test_engine) as db:
        existing = db.scalar(select(Workflow).where(Workflow.name == "single-prediction"))
        if not existing:
            db.add(
                Workflow(
                    id=uuid4(),
                    name="single-prediction",
                    description="Single prediction workflow",
                    repo_url="https://github.com/nf-core/proteinfold",
                    default_revision="dev",
                    config_path="/some/proteinfold.config",
                    prerun_script_path="/some/proteinfold-prerun.sh",
                )
            )
            db.commit()


@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch(
    "app.routes.workflows.prepare_proteinfold_workflow", side_effect=_queue_job_for_route_prepare
)
def test_launch_proteinfold_success(
    mock_prepare, mock_read_csv, mock_upload_csv, client: TestClient, test_engine, default_backend
):
    """Test successful proteinfold workflow launch."""
    _add_proteinfold_workflow(test_engine)
    _mock_samplesheet_staging(
        mock_read_csv, mock_upload_csv, "fasta", "s3://test-bucket/fasta/seq.fasta"
    )

    payload = {
        "launch": {"workflow": "single-prediction", "tool": "colabfold", "runName": "pf-run-1"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "single-prediction",
            "tool": "colabfold",
            "entities": [
                {
                    "id": "seq1",
                    "moleculeType": "protein",
                    "copyNumber": 1,
                    "sequence": "ACDEFGHIK",
                }
            ],
        },
    }

    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "staging"
    run_id = UUID(data["runId"])
    mock_prepare.assert_called_once()
    assert mock_prepare.call_args.kwargs["pipeline"] == "https://github.com/nf-core/proteinfold"
    assert mock_prepare.call_args.kwargs["revision"] == "dev"
    assert mock_prepare.call_args.kwargs["output_id"] == str(run_id)
    with Session(test_engine) as db:
        queued_job = db.scalar(select(QueuedJob).where(QueuedJob.workflow_run_id == run_id))
        assert queued_job is not None
        assert queued_job.status == "staging"


@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_proteinfold_workflow")
def test_launch_proteinfold_queue_preparation_configuration_error(
    mock_prepare, mock_read_csv, mock_upload_csv, client: TestClient, test_engine, default_backend
):
    """Local queue payload configuration errors should return 500."""
    _add_proteinfold_workflow(test_engine)
    mock_prepare.side_effect = WorkflowLaunchError("Missing run name for workflow launch")
    _mock_samplesheet_staging(
        mock_read_csv, mock_upload_csv, "fasta", "s3://test-bucket/fasta/seq.fasta"
    )

    payload = {
        "launch": {
            "workflow": "single-prediction",
            "tool": "colabfold",
            "runName": "pf-run-cfg-err",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "single-prediction",
            "tool": "colabfold",
            "entities": [
                {
                    "id": "seq1",
                    "moleculeType": "protein",
                    "copyNumber": 1,
                    "sequence": "ACDEFGHIK",
                }
            ],
        },
    }

    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 500
    assert "run name" in response.json()["detail"]


@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_proteinfold_workflow")
def test_launch_proteinfold_queue_preparation_error(
    mock_prepare, mock_read_csv, mock_upload_csv, client: TestClient, test_engine, default_backend
):
    """Unexpected queue preparation errors should return 500."""
    _add_proteinfold_workflow(test_engine)
    _mock_samplesheet_staging(
        mock_read_csv, mock_upload_csv, "fasta", "s3://test-bucket/fasta/seq.fasta"
    )
    mock_prepare.side_effect = RuntimeError("queue build failed")

    payload = {
        "launch": {
            "workflow": "single-prediction",
            "tool": "colabfold",
            "runName": "pf-run-exec-err",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "single-prediction",
            "tool": "colabfold",
            "entities": [
                {
                    "id": "seq1",
                    "moleculeType": "protein",
                    "copyNumber": 1,
                    "sequence": "ACDEFGHIK",
                }
            ],
        },
    }

    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to queue local workflow run."


# =============================================================================
# Tests for single-prediction entity validation
# =============================================================================


def _single_prediction_payload(entities, tool="colabfold", **form_extra):
    form_data = {"workflow": "single-prediction", "tool": tool, "entities": entities}
    form_data.update(form_extra)
    return {
        "launch": {"workflow": "single-prediction", "tool": tool, "runName": "sp-val"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": form_data,
    }


def _protein_entity(sequence="ACDEFGHIK", copy_number=1):
    return {
        "id": "seq1",
        "moleculeType": "protein",
        "copyNumber": copy_number,
        "sequence": sequence,
    }


def test_launch_single_prediction_rejects_missing_entities(
    client: TestClient, test_engine, default_backend
):
    _add_proteinfold_workflow(test_engine)
    payload = {
        "launch": {"workflow": "single-prediction", "tool": "colabfold", "runName": "sp-no-ent"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {"workflow": "single-prediction", "tool": "colabfold"},
    }
    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 422
    assert "entities" in response.json()["detail"]


def test_launch_single_prediction_rejects_too_many_entities(
    client: TestClient, test_engine, default_backend
):
    _add_proteinfold_workflow(test_engine)
    payload = _single_prediction_payload([_protein_entity(copy_number=53)])
    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 422
    assert "Too many entities" in response.json()["detail"]


def test_launch_single_prediction_requires_protein(
    client: TestClient, test_engine, default_backend
):
    _add_proteinfold_workflow(test_engine)
    entities = [
        {"id": "seq1", "moleculeType": "dna", "copyNumber": 1, "sequence": "ACGT"},
    ]
    payload = _single_prediction_payload(entities, tool="boltz")
    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 422
    assert "must be a protein" in response.json()["detail"]


def test_launch_single_prediction_rejects_oversized_alphafold2(
    client: TestClient, test_engine, default_backend
):
    _add_proteinfold_workflow(test_engine)
    payload = _single_prediction_payload([_protein_entity(sequence="A" * 1000)], tool="alphafold2")
    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 422
    assert "less than 1000" in response.json()["detail"]


@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch(
    "app.routes.workflows.prepare_proteinfold_workflow", side_effect=_queue_job_for_route_prepare
)
def test_launch_single_prediction_boltz_potentials_reduces_limit(
    mock_prepare, mock_read_csv, mock_upload_csv, client: TestClient, test_engine, default_backend
):
    _add_proteinfold_workflow(test_engine)
    _mock_samplesheet_staging(
        mock_read_csv, mock_upload_csv, "fasta", "s3://test-bucket/fasta/seq.fasta"
    )

    ok_payload = _single_prediction_payload(
        [_protein_entity(sequence="A" * 1999)], tool="boltz", boltz_use_potentials=True
    )
    assert client.post("/api/workflows/launch", json=ok_payload).status_code == 201

    over_payload = _single_prediction_payload(
        [_protein_entity(sequence="A" * 2000)], tool="boltz", boltz_use_potentials=True
    )
    response = client.post("/api/workflows/launch", json=over_payload)
    assert response.status_code == 422
    assert "less than 2000" in response.json()["detail"]
    mock_prepare.assert_called_once()


# =============================================================================
# Tests for require_workflow_execution_role
# =============================================================================


_LAUNCH_PAYLOAD = {
    "launch": {"workflow": "de-novo-design", "tool": "bindcraft", "runName": "role-test-run"},
    "s3InputKey": "inputs/samplesheets/test.csv",
    "formData": {"workflow": "de-novo-design", "tool": "bindcraft"},
}


@pytest.mark.parametrize("selection_method", list(BackendSelectionMethod))
def test_launch_requires_enabled_backend(
    client, test_engine, default_backend, mock_repo_staging, selection_method
):
    with Session(test_engine) as session:
        BackendSelectionSettings.current_settings(session).selection_method = selection_method
        backend = ComputeBackend.get_by_name(session, ComputeBackendName.GADI)
        session.delete(backend)
        session.commit()

    response = client.post("/api/workflows/launch", json=_LAUNCH_PAYLOAD)

    assert response.status_code == 503
    assert response.json()["detail"] == "No compute backend could be selected."
    mock_repo_staging.assert_not_called()
    with Session(test_engine) as session:
        assert session.scalar(select(func.count()).select_from(WorkflowRun)) == 0


def test_launch_requires_backend_selection_settings(client, test_engine, mock_repo_staging):
    with Session(test_engine) as session:
        session.delete(BackendSelectionSettings.current_settings(session))
        session.commit()

    response = client.post("/api/workflows/launch", json=_LAUNCH_PAYLOAD)

    assert response.status_code == 503
    assert response.json()["detail"] == "Backend selection settings are not configured."
    mock_repo_staging.assert_not_called()
    with Session(test_engine) as session:
        assert session.scalar(select(func.count()).select_from(WorkflowRun)) == 0


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_allowed_with_workflow_role(mock_prepare, role_check_client, monkeypatch):
    """Users holding the workflow execution role can launch."""
    monkeypatch.setenv("DB_ADMIN_ROLES_CLAIM", ROLES_CLAIM)
    monkeypatch.setenv("WORKFLOW_EXECUTION_ROLE", WORKFLOW_ROLE)

    with patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={ROLES_CLAIM: [WORKFLOW_ROLE]},
    ):
        response = role_check_client.post(
            "/api/workflows/launch",
            json=_LAUNCH_PAYLOAD,
            headers={"Authorization": "Bearer mock-token"},
        )

    assert response.status_code == 201
    assert response.json()["status"] == "staging"
    mock_prepare.assert_called_once()


def test_launch_denied_without_workflow_role(role_check_client, monkeypatch):
    """Users without the workflow execution role receive HTTP 403."""
    monkeypatch.setenv("DB_ADMIN_ROLES_CLAIM", ROLES_CLAIM)
    monkeypatch.setenv("WORKFLOW_EXECUTION_ROLE", WORKFLOW_ROLE)

    with patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={ROLES_CLAIM: ["biocommons/group/other"]},
    ):
        response = role_check_client.post(
            "/api/workflows/launch",
            json=_LAUNCH_PAYLOAD,
            headers={"Authorization": "Bearer mock-token"},
        )

    assert response.status_code == 403
    assert "Workflow execution role required" in response.json()["detail"]


def test_create_app_fails_when_workflow_env_vars_unset(monkeypatch, mocker, test_get_settings):
    """create_app() raises ValidationError when required workflow env vars are missing."""
    monkeypatch.delenv("AUTH_WORKFLOW_EXECUTION_ROLE")
    mocker.patch("app.main.get_settings", test_get_settings)
    with pytest.raises(ValidationError, match="workflow_execution_role"):
        from app.main import create_app

        create_app()


# =============================================================================
# Fixtures and tests for interaction-screening (WISPS) launch path
# =============================================================================


@pytest.fixture
def wisps_client(test_engine, default_backend):
    """Test client with both BindCraft and interaction-screening workflows in the DB."""
    from sqlalchemy.orm import sessionmaker

    from app.main import create_app

    application = create_app()
    user_id = UUID("11111111-1111-1111-1111-111111111111")

    SessionLocal = sessionmaker(
        bind=test_engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    setup_session = SessionLocal()
    setup_session.merge(default_backend)

    if not setup_session.get(AppUser, user_id):
        setup_session.add(
            AppUser(
                id=user_id,
                auth0_user_id="auth0|test-user",
                name="Test User",
                email="test@example.com",
            )
        )

    from sqlalchemy import select as sa_select

    existing_bc = setup_session.scalar(sa_select(Workflow).where(Workflow.name == "BindCraft"))
    if not existing_bc:
        setup_session.add(
            Workflow(
                id=uuid4(),
                name="BindCraft",
                description="Test BindCraft workflow",
                repo_url="https://github.com/test/repo",
                default_revision="dev",
                config_path="/some/proteindj.config",
            )
        )

    existing_wisps = setup_session.scalar(
        sa_select(Workflow).where(Workflow.name == "interaction-screening")
    )
    if not existing_wisps:
        setup_session.add(
            Workflow(
                id=uuid4(),
                name="interaction-screening",
                description="WISPS interaction screening workflow",
                repo_url="https://github.com/test/wisps",
                default_revision="main",
                config_path="/some/config.nf",
                prerun_script_path="/some/wisps-prerun.sh",
            )
        )

    setup_session.commit()
    setup_session.close()

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    from app.routes.dependencies import require_workflow_execution_role

    application.dependency_overrides[get_db] = _get_db
    application.dependency_overrides[get_current_user_id] = lambda: user_id
    application.dependency_overrides[require_workflow_execution_role] = lambda: None

    with (
        patch("app.routes.workflows.read_s3_file", return_value=">protein\nMAGT\n"),
        TestClient(application) as c,
    ):
        yield c


@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_interaction_screening_success(
    mock_prepare, mock_read_csv, mock_upload_rows, wisps_client: TestClient, test_engine
):
    """Test successful interaction-screening workflow launch."""
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "wisps-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "staging"
    run_id = UUID(data["runId"])
    mock_prepare.assert_called_once()
    call_kwargs = mock_prepare.call_args.kwargs
    assert call_kwargs["form_data"].queryFastaS3Uri == IS_QUERY_URI
    assert call_kwargs["form_data"].targetFastaS3Uri == IS_TARGET_URI
    assert call_kwargs["pipeline"] == "https://github.com/test/wisps"
    assert call_kwargs["revision"] in {"dev", "main"}
    assert call_kwargs["output_id"] == str(run_id)
    # The pipeline gets the corrected samplesheet, not the S3-URI one.
    assert call_kwargs["staged_input_location"].endswith(
        f"/interaction-screening/{run_id}/corrected.csv"
    )

    # The corrected samplesheet keeps both rows, with Gadi-local FASTA paths.
    rewritten_rows = mock_upload_rows.call_args.args[0]
    assert [(r["id"], r["group"]) for r in rewritten_rows] == [("query", "g1"), ("target", "g2")]
    query_path, target_path = (r["sequence"] for r in rewritten_rows)
    assert query_path.endswith(
        f"/interaction-screening/{run_id}/20260101_120000_wisps-run_query.fasta"
    )
    assert target_path.endswith(
        f"/interaction-screening/{run_id}/20260101_120000_wisps-run_target.fasta"
    )

    with Session(test_engine) as db:
        created_run = db.execute(
            select(
                WorkflowRun.id,
                WorkflowRun.seqera_run_id,
                WorkflowRun.run_name,
                WorkflowRun.submitted_form_data,
                WorkflowRun.submission_timestamp,
            ).where(WorkflowRun.id == run_id)
        ).first()
        assert created_run is not None
        assert created_run.seqera_run_id is None
        assert created_run.run_name == "wisps-run"
        assert created_run.submitted_form_data["queryFastaS3Uri"] == IS_QUERY_URI
        assert created_run.submitted_form_data["targetFastaS3Uri"] == IS_TARGET_URI
        assert created_run.submission_timestamp is not None
        queued_job = db.scalar(select(QueuedJob).where(QueuedJob.workflow_run_id == created_run.id))
        assert queued_job is not None
        assert queued_job.status == "staging"

        # The corrected samplesheet and both FASTAs it references must be
        # staged - _notify_launcher only flips "staging" -> "pending" once every
        # input DataTransfer for this run is completed.
        transfers = db.scalars(
            select(DataTransfer).where(DataTransfer.workflow_run_id == created_run.id)
        ).all()
        assert {t.source_location: t.destination_location for t in transfers} == {
            "s3://test-s3-bucket/inputs/samplesheets/corrected.csv": call_kwargs[
                "staged_input_location"
            ],
            IS_QUERY_URI: query_path,
            IS_TARGET_URI: target_path,
        }


@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_records_per_run_work_dir(
    mock_prepare, mock_read_csv, mock_upload_rows, wisps_client: TestClient, test_engine
):
    """Each run gets its own workdir, "<base workdir>/<run id>", recorded on
    workflow_runs and sent to Seqera."""
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    with Session(test_engine) as session:
        backend = session.scalar(select(ComputeBackend))
        backend.base_work_dir = "/backend-specific/work"
        session.commit()
    expected_work_dir = "/backend-specific/work"

    run_ids = []
    for run_name in ("workdir-run-1", "workdir-run-2"):
        response = wisps_client.post(
            "/api/workflows/launch",
            json={
                "launch": {
                    "workflow": "interaction-screening",
                    "tool": "boltz",
                    "runName": run_name,
                },
                "s3InputKey": "inputs/samplesheets/test.csv",
                "formData": IS_FORM_DATA,
            },
        )
        assert response.status_code == 201
        run_ids.append(UUID(response.json()["runId"]))

    with Session(test_engine) as db:
        work_dirs = dict(
            db.execute(
                select(WorkflowRun.id, WorkflowRun.work_dir).where(WorkflowRun.id.in_(run_ids))
            ).all()
        )
    assert work_dirs == {run_id: f"{expected_work_dir}/{run_id}" for run_id in run_ids}
    sent_work_dirs = [call.kwargs["workflow_run"].work_dir for call in mock_prepare.call_args_list]
    assert sent_work_dirs == [f"{expected_work_dir}/{run_id}" for run_id in run_ids]


@pytest.mark.parametrize("missing", ["queryFastaS3Uri", "targetFastaS3Uri"])
def test_launch_interaction_screening_missing_fasta(missing, wisps_client: TestClient):
    """A missing query/target FASTA URI in formData should return 422."""
    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {k: v for k, v in IS_FORM_DATA.items() if k != missing},
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 422
    assert missing in response.json()["detail"]


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": "query", "sequence": IS_QUERY_URI, "group": "g1", "type": "protein"}],
        [
            {"id": "query", "sequence": IS_QUERY_URI, "group": "g1", "type": "protein"},
            {"id": "target", "sequence": "/local/target.fasta", "group": "g2", "type": "protein"},
        ],
    ],
    ids=["missing-target-row", "non-s3-sequence"],
)
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow")
def test_launch_interaction_screening_rejects_bad_samplesheet(
    mock_prepare, mock_read_csv, rows, wisps_client: TestClient
):
    """The samplesheet must have one g1 and one g2 row, each with an S3 URI."""
    mock_read_csv.return_value = rows
    payload = {
        "launch": {"workflow": "interaction-screening", "tool": "boltz", "runName": "bad-sheet"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 422
    mock_prepare.assert_not_called()


@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow")
def test_launch_interaction_screening_queue_preparation_configuration_error(
    mock_prepare, mock_read_csv, mock_upload_rows, wisps_client: TestClient, test_engine
):
    """Local queue payload configuration errors should return 500."""
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    mock_prepare.side_effect = WorkflowLaunchError("Missing output identifier for workflow launch")

    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "wisps-run-cfg-err",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 500
    assert "output identifier" in response.json()["detail"]
    with Session(test_engine) as db:
        count = db.scalar(
            select(func.count())
            .select_from(WorkflowRun)
            .where(WorkflowRun.run_name == "wisps-run-cfg-err")
        )
        assert count == 0


@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow")
def test_launch_interaction_screening_queue_preparation_error(
    mock_prepare, mock_read_csv, mock_upload_rows, wisps_client: TestClient, test_engine
):
    """Unexpected queue preparation errors should return 500."""
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    mock_prepare.side_effect = RuntimeError("queue build failed")

    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "wisps-run-exec-err",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to queue local workflow run."
    with Session(test_engine) as db:
        count = db.scalar(
            select(func.count())
            .select_from(WorkflowRun)
            .where(WorkflowRun.run_name == "wisps-run-exec-err")
        )
        assert count == 0


@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_with_workflow_field_in_launch(
    mock_prepare, mock_read_csv, mock_upload_rows, wisps_client: TestClient, test_engine
):
    """The new frontend format using launch.workflow is accepted alongside launch.tool."""
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "wisps-run-workflow-field",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    run_id = UUID(response.json()["runId"])
    assert response.json()["status"] == "staging"
    mock_prepare.assert_called_once()

    with Session(test_engine) as db:
        created_run = db.execute(
            select(WorkflowRun.run_name).where(WorkflowRun.id == run_id)
        ).first()
        assert created_run is not None
        assert created_run.run_name == "wisps-run-workflow-field"


# Tests for GET /api/workflows/credits
# =============================================================================


def test_get_workflow_credits_returns_all_categories(client: TestClient):
    """The credits endpoint returns the cost rules for every workflow category."""
    response = client.get("/api/workflows/credits")

    assert response.status_code == 200
    workflows = response.json()["workflows"]
    by_category = {wf["category"]: wf for wf in workflows}

    assert set(by_category) == {
        "de-novo-design",
        "single-prediction",
        "bulk-prediction",
        "interaction-screening",
    }


def test_get_workflow_credits_multipliers_match_spec(client: TestClient):
    """Tool multipliers and cost basis match the SBP credit-calculation spec."""
    from app.services.credits import CreditBasis

    response = client.get("/api/workflows/credits")
    assert response.status_code == 200
    by_category = {wf["category"]: wf for wf in response.json()["workflows"]}

    de_novo = by_category["de-novo-design"]
    assert de_novo["basis"] == CreditBasis.FINAL_DESIGN_COUNT.value
    assert de_novo["toolMultipliers"] == {"bindcraft": 10, "rfdiffusion": 4}

    single = by_category["single-prediction"]
    assert single["basis"] == CreditBasis.CONSTANT.value
    assert single["toolMultipliers"] == {"boltz": 50, "colabfold": 50, "alphafold2": 50}

    bulk = by_category["bulk-prediction"]
    assert bulk["basis"] == CreditBasis.FASTA_SIZE_PER_ENTRY.value
    assert bulk["toolMultipliers"] == {}

    screening = by_category["interaction-screening"]
    assert screening["basis"] == CreditBasis.FASTA_SIZE_PER_PAIR.value
    assert screening["toolMultipliers"] == {}
    assert screening["toolSizeMultipliers"] == {
        "boltz": [
            {"minLength": 1, "maxLength": 1000, "multiplier": 1},
            {"minLength": 1001, "maxLength": 2000, "multiplier": 3},
            {"minLength": 2001, "maxLength": 3000, "multiplier": 5},
            {"minLength": 3001, "maxLength": 4000, "multiplier": 9},
        ],
        "colabfold": [
            {"minLength": 1, "maxLength": 1000, "multiplier": 3},
            {"minLength": 1001, "maxLength": 2000, "multiplier": 10},
            {"minLength": 2001, "maxLength": 3000, "multiplier": 20},
            {"minLength": 3001, "maxLength": 4000, "multiplier": 50},
        ],
    }
    assert bulk["toolSizeMultipliers"] == screening["toolSizeMultipliers"]


# ── Server-side credit deduction at launch ───────────────────────────────────

TEST_USER_ID = UUID("11111111-1111-1111-1111-111111111111")


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_deducts_credits_when_enabled(
    mock_prepare,
    client,
    test_engine,
    monkeypatch,
    mock_settings,
    default_backend,
):
    """With credits enabled, a successful de-novo launch deducts multiplier × designs."""
    mock_settings.enable_credits = True
    client.app.dependency_overrides[get_settings] = lambda: mock_settings
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=100))
        db.commit()

    payload = {
        "launch": {"workflow": "de-novo-design", "tool": "bindcraft", "runName": "credit-run"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "id": "s1",
            "max_trajectories": 3,
        },
    }
    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    assert response.json()["status"] == "staging"
    run_id = UUID(response.json()["runId"])
    mock_prepare.assert_called_once()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
        credit_cost = db.scalar(select(WorkflowRun.credit_cost).where(WorkflowRun.id == run_id))
    assert credit == 70  # 100 − (10 × 3)
    assert credit_cost == 30  # persisted on the run for admin display


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_rejected_when_insufficient_credits(
    mock_prepare, client, test_engine, monkeypatch, mock_settings, default_backend
):
    """With credits enabled, an unaffordable launch is rejected (402) and not queued."""
    monkeypatch.setenv("ENABLE_CREDITS", "true")
    mock_settings.enable_credits = True
    client.app.dependency_overrides[get_settings] = lambda: mock_settings
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=10))
        db.commit()

    payload = {
        "launch": {"workflow": "de-novo-design", "tool": "bindcraft", "runName": "credit-run"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "id": "s1",
            "max_trajectories": 3,
        },
    }
    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 402
    mock_prepare.assert_not_called()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
    assert credit == 10  # unchanged


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_does_not_deduct_when_credits_disabled(
    mock_prepare, client, test_engine, monkeypatch, default_backend
):
    """With credits disabled (default), launches never touch the balance."""
    monkeypatch.delenv("ENABLE_CREDITS", raising=False)
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=5))
        db.commit()

    payload = {
        "launch": {"workflow": "de-novo-design", "tool": "bindcraft", "runName": "nocredit-run"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "id": "s1",
            "max_trajectories": 999,
        },
    }
    response = client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    assert response.json()["status"] == "staging"
    run_id = UUID(response.json()["runId"])
    mock_prepare.assert_called_once()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
        credit_cost = db.scalar(select(WorkflowRun.credit_cost).where(WorkflowRun.id == run_id))
    assert credit == 5  # unchanged
    assert credit_cost is None  # uncosted while credits are disabled


# ── Server-side credit deduction for WISPS (bulk-prediction / interaction-screening) ──


def _add_bulk_prediction_workflow(test_engine):
    """Helper to add a bulk-prediction workflow to the test DB."""
    with Session(test_engine) as db:
        existing = db.scalar(select(Workflow).where(Workflow.name == "bulk-prediction"))
        if not existing:
            db.add(
                WorkflowFactory.build(
                    name="bulk-prediction",
                    tool=None,
                    description="WISPS bulk prediction workflow",
                    repo_url="https://github.com/test/wisps",
                    default_revision="main",
                    config_path="/some/config.nf",
                )
            )
            db.commit()


def _fasta_with(count: int, prefix: str) -> str:
    return "".join(f">{prefix}{i}\nMAGT\n" for i in range(count))


BULK_FASTA_URI = "s3://test-s3-bucket/input/20260101_120000_bulk-run_sequences.fasta"
BULK_FORM_DATA = {
    "workflow": "bulk-prediction",
    "tool": "boltz",
    "fastaS3Uri": BULK_FASTA_URI,
}


def _mock_bulk_prediction_staging(mock_read_csv, mock_upload_csv):
    """Configure the single-row samplesheet that _stage_referenced_samplesheet_file
    reads, rewrites and re-uploads for bulk-prediction."""
    mock_read_csv.side_effect = lambda *_a, **_k: [
        {"id": "bulk", "sequence": BULK_FASTA_URI, "type": "protein"}
    ]
    mock_upload_csv.return_value = S3UploadResult(
        success=True, file_key="inputs/samplesheets/corrected.csv", bucket="test-s3-bucket"
    )


@patch("app.routes.workflows.read_s3_file")
@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_bulk_prediction_stages_single_multi_fasta(
    mock_prepare,
    mock_read_csv,
    mock_upload_csv,
    mock_read_file,
    wisps_client: TestClient,
    test_engine,
    mock_settings,
):
    """Bulk-prediction stages the one multi-FASTA its samplesheet row references
    and hands the pipeline a samplesheet pointing at the Gadi-local copy."""
    _add_bulk_prediction_workflow(test_engine)
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    _mock_bulk_prediction_staging(mock_read_csv, mock_upload_csv)
    mock_read_file.return_value = ">protein\nMAGT\n"
    payload = {
        "launch": {"workflow": "bulk-prediction", "tool": "boltz", "runName": "bulk-run"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": BULK_FORM_DATA,
    }

    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    mock_read_file.assert_awaited_once_with(
        "input/20260101_120000_bulk-run_sequences.fasta", settings=mock_settings
    )
    mock_read_csv.assert_awaited_once_with(payload["s3InputKey"], settings=mock_settings)
    run_id = UUID(response.json()["runId"])
    call_kwargs = mock_prepare.call_args.kwargs
    assert call_kwargs["form_data"].fastaS3Uri == BULK_FASTA_URI
    assert call_kwargs["staged_input_location"].endswith(f"/bulk-prediction/{run_id}/corrected.csv")
    rewritten_row = mock_upload_csv.call_args.args[0]
    fasta_path = rewritten_row["sequence"]
    assert rewritten_row["id"] == "bulk"
    assert fasta_path.endswith(
        f"/bulk-prediction/{run_id}/20260101_120000_bulk-run_sequences.fasta"
    )

    with Session(test_engine) as db:
        transfers = db.scalars(
            select(DataTransfer).where(DataTransfer.workflow_run_id == run_id)
        ).all()
    assert {t.source_location: t.destination_location for t in transfers} == {
        "s3://test-s3-bucket/inputs/samplesheets/corrected.csv": call_kwargs[
            "staged_input_location"
        ],
        BULK_FASTA_URI: fasta_path,
    }


@pytest.mark.parametrize(
    ("tool", "fasta_text", "expected_cost"),
    [
        ("boltz", _fasta_with(5, "seq"), 5),
        (
            "boltz",
            ">short\n" + "A" * 800 + "\n>complex\n" + "A" * 800 + ":\n" + "C" * 700 + "\n",
            4,
        ),
        (
            "colabfold",
            ">short\n" + "A" * 800 + "\n>complex\n" + "A" * 800 + ":\n" + "C" * 700 + "\n",
            13,
        ),
    ],
)
@patch("app.routes.workflows.read_s3_file")
@patch("app.services.data_movement.upload_csv_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_bulk_prediction_deducts_credits_when_enabled(
    mock_prepare,
    mock_read_csv,
    mock_upload_csv,
    mock_read_file,
    wisps_client: TestClient,
    test_engine,
    mock_settings,
    tool,
    fasta_text,
    expected_cost,
):
    """Charge the sum of S3 record size multipliers, including combined chains."""
    _add_bulk_prediction_workflow(test_engine)
    mock_settings.enable_credits = True
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    _mock_bulk_prediction_staging(mock_read_csv, mock_upload_csv)
    mock_read_file.side_effect = lambda key, *, settings: {
        "input/20260101_120000_bulk-run_sequences.fasta": fasta_text
    }[key]
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=100))
        db.commit()

    payload = {
        "launch": {"workflow": "bulk-prediction", "tool": tool, "runName": "bulk-run"},
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": {**BULK_FORM_DATA, "tool": tool, "fastaContent": _fasta_with(1, "fake")},
    }
    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    mock_read_file.assert_awaited_once_with(
        "input/20260101_120000_bulk-run_sequences.fasta", settings=mock_settings
    )
    mock_read_csv.assert_awaited_once_with(payload["s3InputKey"], settings=mock_settings)
    run_id = UUID(response.json()["runId"])
    mock_prepare.assert_called_once()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
        credit_cost = db.scalar(select(WorkflowRun.credit_cost).where(WorkflowRun.id == run_id))
    assert credit == 100 - expected_cost
    assert credit_cost == expected_cost


@pytest.mark.parametrize(
    ("fasta_text", "balance", "expected_status"),
    [
        (">complex\n" + "A" * 800 + ":" + "C" * 700, 2, 402),
        (">oversize\n" + "A" * 4001, 100, 422),
        (">empty\n", 100, 422),
        ("", 100, 422),
        ("ACDE\n>record\nACDE", 100, 422),
    ],
)
@patch("app.routes.workflows.read_s3_file")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_bulk_prediction_rejects_invalid_or_unaffordable_inputs(
    mock_prepare,
    mock_read_csv,
    mock_read_file,
    wisps_client,
    test_engine,
    mock_settings,
    fasta_text,
    balance,
    expected_status,
):
    _add_bulk_prediction_workflow(test_engine)
    mock_settings.enable_credits = True
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    mock_read_csv.return_value = [{"id": "bulk", "sequence": BULK_FASTA_URI, "type": "protein"}]
    mock_read_file.return_value = fasta_text
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=balance))
        db.commit()

    response = wisps_client.post(
        "/api/workflows/launch",
        json={
            "launch": {"workflow": "bulk-prediction", "tool": "boltz", "runName": "bulk-run"},
            "s3InputKey": "inputs/samplesheets/test.csv",
            "formData": BULK_FORM_DATA,
        },
    )

    assert response.status_code == expected_status
    mock_prepare.assert_not_called()
    with Session(test_engine) as db:
        assert db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID)) == balance
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 0


@patch("app.routes.workflows.upload_bulk_prediction_samplesheet_to_s3")
def test_upload_bulk_prediction_dataset_endpoint(mock_upload, wisps_client: TestClient):
    mock_upload.return_value = S3UploadResult(
        success=True, file_key="inputs/samplesheets/bulk.csv", bucket="test-s3-bucket"
    )

    response = wisps_client.post(
        "/api/workflows/datasets/bulk-prediction/upload",
        json={"runId": "bulk-run", "fastaS3Uri": BULK_FASTA_URI},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["s3Key"] == "inputs/samplesheets/bulk.csv"
    assert body["splitOutputDir"] is None
    assert mock_upload.call_args.args[:2] == (BULK_FASTA_URI, "bulk-run")


def test_upload_bulk_prediction_dataset_endpoint_rejects_sequences_payload(
    wisps_client: TestClient,
):
    """The old per-sequence payload is rejected now that one multi-FASTA is sent."""
    response = wisps_client.post(
        "/api/workflows/datasets/bulk-prediction/upload",
        json={"runId": "bulk-run", "sequences": [{"id": "s1", "sequence": "MAGT"}]},
    )

    assert response.status_code == 422


@pytest.mark.parametrize(("tool", "expected_cost"), [("boltz", 12), ("colabfold", 43)])
@patch("app.routes.workflows.read_s3_file")
@patch("app.services.data_movement.upload_samplesheet_rows_to_s3")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_interaction_screening_deducts_credits_when_enabled(
    mock_prepare,
    mock_read_csv,
    mock_upload_rows,
    mock_read_file,
    wisps_client: TestClient,
    test_engine,
    mock_settings,
    tool,
    expected_cost,
):
    """Charge each pair's combined length using the samplesheet's S3 FASTAs."""
    mock_settings.enable_credits = True
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    _mock_interaction_screening_staging(mock_read_csv, mock_upload_rows)
    fasta_by_key = {
        "input/20260101_120000_wisps-run_query.fasta": ">q1\n" + "A" * 400 + "\n>q2\n" + "A" * 1200,
        "input/20260101_120000_wisps-run_target.fasta": ">t1\n"
        + "A" * 400
        + "\n>t2\n"
        + "A" * 1000,
    }
    mock_read_file.side_effect = lambda key, *, settings: fasta_by_key[key]
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=100))
        db.commit()

    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": tool,
            "runName": "wisps-credit-run",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }
    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == 201
    assert mock_read_file.await_count == 2
    mock_read_file.assert_has_awaits([call(key, settings=mock_settings) for key in fasta_by_key])
    mock_read_csv.assert_awaited_once_with(payload["s3InputKey"], settings=mock_settings)
    run_id = UUID(response.json()["runId"])
    mock_prepare.assert_called_once()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
        credit_cost = db.scalar(select(WorkflowRun.credit_cost).where(WorkflowRun.id == run_id))
    assert credit == 100 - expected_cost
    assert credit_cost == expected_cost


@pytest.mark.parametrize(
    ("fasta_text", "expected_status"),
    [(_fasta_with(1, "s"), 402), (">s\n" + "A" * 2001, 422)],
)
@patch("app.routes.workflows.read_s3_file")
@patch("app.routes.workflows.read_csv_from_s3")
@patch("app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_interaction_screening_rejects_invalid_or_unaffordable_inputs(
    mock_prepare,
    mock_read_csv,
    mock_read_file,
    wisps_client: TestClient,
    test_engine,
    mock_settings,
    fasta_text,
    expected_status,
):
    """Reject unsupported pair lengths or insufficient credits before queuing."""
    mock_settings.enable_credits = True
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    mock_read_csv.return_value = [
        {"id": "query", "sequence": IS_QUERY_URI, "group": "g1", "type": "protein"},
        {"id": "target", "sequence": IS_TARGET_URI, "group": "g2", "type": "protein"},
    ]
    mock_read_file.return_value = fasta_text
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=0))
        db.commit()

    payload = {
        "launch": {
            "workflow": "interaction-screening",
            "tool": "boltz",
            "runName": "wisps-insufficient",
        },
        "s3InputKey": "inputs/samplesheets/test.csv",
        "formData": IS_FORM_DATA,
    }
    response = wisps_client.post("/api/workflows/launch", json=payload)

    assert response.status_code == expected_status
    if expected_status == 422:
        assert "4002 is unsupported" in response.json()["detail"]
    mock_prepare.assert_not_called()
    with Session(test_engine) as db:
        credit = db.scalar(select(AppUser.credit).where(AppUser.id == TEST_USER_ID))
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 0
    assert credit == 0  # unchanged


@pytest.mark.parametrize(
    "invalid", ["workflow_disabled", "empty_override", "empty_workspace", "missing_globus"]
)
def test_invalid_backend_config_fails_before_staging(
    client,
    test_db,
    default_backend,
    persistent_models,
    mock_repo_staging,
    monkeypatch,
    invalid,
):
    workflow = test_db.scalar(select(Workflow).where(Workflow.name == "de-novo-design"))
    if invalid in ("workflow_disabled", "empty_override"):
        BackendWorkflowSettingsFactory.create_sync(
            compute_backend=default_backend,
            workflow=workflow,
            enabled=invalid != "workflow_disabled",
            config_path="" if invalid == "empty_override" else None,
            ref_database_dir=None,
        )
    elif invalid == "empty_workspace":
        default_backend.seqera_workspace_id = ""
        test_db.commit()
    else:
        monkeypatch.setenv("GADI_GLOBUS_CLIENT_SECRET", "")
    response = client.post("/api/workflows/launch", json=_LAUNCH_PAYLOAD)
    assert response.status_code == 503
    mock_repo_staging.assert_not_called()
    assert test_db.scalar(select(func.count()).select_from(WorkflowRun)) == 0


@patch("app.routes.workflows.prepare_proteindj_workflow", side_effect=_queue_job_for_route_prepare)
def test_launch_uses_workflow_override(
    mock_prepare,
    client,
    test_db,
    default_backend,
    persistent_models,
):
    workflow = test_db.scalar(select(Workflow).where(Workflow.name == "de-novo-design"))
    BackendWorkflowSettingsFactory.create_sync(
        compute_backend=default_backend,
        workflow=workflow,
        enabled=True,
        config_path="/backend/custom.config",
        ref_database_dir="/backend/database",
    )
    response = client.post("/api/workflows/launch", json=_LAUNCH_PAYLOAD)
    assert response.status_code == 201
    config = mock_prepare.call_args.kwargs["launch_config"]
    assert config.config_path == "/backend/custom.config"
    assert config.ref_database_dir == "/backend/database"


@pytest.mark.parametrize("data_mode", list(DataTransferMode))
@pytest.mark.parametrize("repo_mode", list(RepositoryTransferMode))
def test_launch_prepares_proteindj_with_resolved_backend_config(
    client,
    test_db,
    default_backend,
    persistent_models,
    tmp_path,
    mocker,
    repo_mode,
    data_mode,
):
    from app.db.models import WorkflowRepoStatus
    from app.services.workflow_repo_staging import prepare_repository

    default_backend.data_transfer = data_mode
    default_backend.repository_transfer = repo_mode
    test_db.commit()
    mocker.patch("app.routes.workflows.prepare_repository", side_effect=prepare_repository)
    resolve = mocker.patch(
        "app.services.workflow_repo_staging.resolve_latest_commit_sha", return_value="launch-sha"
    )
    workflow = test_db.scalar(select(Workflow).where(Workflow.name == "de-novo-design"))
    config_path = tmp_path / "backend.config"
    config_path.write_text("// backend launch configuration\n")
    BackendWorkflowSettingsFactory.create_sync(
        compute_backend=default_backend,
        workflow=workflow,
        enabled=True,
        config_path=str(config_path),
        ref_database_dir=None,
    )
    payload = {
        "launch": {"workflow": "de-novo-design", "tool": "bindcraft", "runName": "real-prepare"},
        "s3InputKey": "inputs/pdb/input.pdb",
        "formData": {
            "workflow": "de-novo-design",
            "tool": "bindcraft",
            "starting_pdb": "s3://bucket/input.pdb",
            "number_of_final_designs": 1,
            "min_length": 100,
            "max_length": 150,
            "target_hotspot_residues": "A20",
        },
    }
    response = client.post("/api/workflows/launch", json=payload)
    assert response.status_code == 201, response.text
    job = test_db.scalar(
        select(QueuedJob).where(QueuedJob.workflow_run_id == UUID(response.json()["runId"]))
    )
    assert "// backend launch configuration" in job.launch_payload["configText"]
    assert job.launch_payload["workspaceId"] == default_backend.seqera_workspace_id

    assert job.repository_transfer == repo_mode
    assert job.launch_payload["pipeline"] == workflow.repo_url
    assert job.launch_payload["revision"] == workflow.default_revision
    assert "export NXF_OFFLINE=true" in job.launch_payload["preRunScript"]
    if repo_mode == RepositoryTransferMode.NATIVE:
        resolve.assert_not_called()
        assert job.repository_location is None
        assert job.repository_ready
        assert test_db.scalar(select(func.count()).select_from(WorkflowRepoStatus)) == 0
        assert "NXF_ASSETS" not in job.launch_payload["preRunScript"]
        assert "chmod +x" not in job.launch_payload["preRunScript"]
    else:
        resolve.assert_called_once()
        repo = WorkflowRepoStatus.get_for_workflow(test_db, default_backend.id, workflow.id)
        assert job.repository_location == repo.location
        assert not job.repository_ready
        assert "NXF_ASSETS" in job.launch_payload["preRunScript"]
        assert "chmod +x" in job.launch_payload["preRunScript"]
    assert (
        not {"repository_transfer", "repository_location", "repository_ready"}
        & job.launch_payload.keys()
    )

    input_rows = test_db.scalars(
        select(RunInput).where(RunInput.run_id == job.workflow_run_id)
    ).all()
    assert len(input_rows) == 1
    if data_mode == DataTransferMode.NATIVE:
        assert input_rows[0].data_transfer_id is None
        assert "s3://bucket/input.pdb" in job.launch_payload["paramsText"]
        assert f"s3://test-s3-bucket/{job.workflow_run_id}" in job.launch_payload["paramsText"]
        assert test_db.scalar(select(func.count()).select_from(DataTransfer)) == 0
    else:
        assert input_rows[0].data_transfer_id is not None
        assert "/test/input/" in job.launch_payload["paramsText"]
        assert "/test/output/" in job.launch_payload["paramsText"]
    assert job.status == "staging"
    if data_mode == DataTransferMode.NATIVE and repo_mode == RepositoryTransferMode.NATIVE:
        from app.scheduler.jobs import promote_staging_jobs

        promote_staging_jobs(db_session=test_db)
        test_db.refresh(job)
        assert job.status == "pending"


@pytest.mark.parametrize("credits_enabled", [False, True])
@pytest.mark.parametrize("workflow_name", ["bulk-prediction", "interaction-screening"])
@pytest.mark.parametrize("invalid_fasta", [">p\nAC1X", ">p\nACD::EF", ">empty\n", ""])
def test_wisps_launch_validates_s3_fasta_independently_of_credits(
    wisps_client, test_engine, mock_settings, credits_enabled, workflow_name, invalid_fasta
):
    _add_bulk_prediction_workflow(test_engine)
    mock_settings.enable_credits = credits_enabled
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    rows = (
        [{"id": "bulk", "sequence": BULK_FASTA_URI, "type": "protein"}]
        if workflow_name == "bulk-prediction"
        else [
            {"sequence": IS_QUERY_URI, "group": "g1"},
            {"sequence": IS_TARGET_URI, "group": "g2"},
        ]
    )
    # Interaction screening validates both files, including invalid target entries.
    with (
        patch("app.routes.workflows.read_csv_from_s3", return_value=rows),
        patch(
            "app.routes.workflows.read_s3_file",
            side_effect=(
                [">valid\nACD", invalid_fasta]
                if workflow_name == "interaction-screening"
                else [invalid_fasta]
            ),
        ),
        patch("app.routes.workflows.prepare_wisps_workflow") as prepare,
        patch("app.services.data_movement.upload_csv_to_s3") as upload_csv,
        patch("app.services.data_movement.upload_samplesheet_rows_to_s3") as upload_rows,
    ):
        response = wisps_client.post(
            "/api/workflows/launch",
            json={
                "launch": {"workflow": workflow_name, "tool": "boltz"},
                "s3InputKey": "inputs/samplesheets/test.csv",
                "formData": {
                    **(BULK_FORM_DATA if workflow_name == "bulk-prediction" else IS_FORM_DATA),
                    "fastaContent": ">client_supplied\nACD",
                },
            },
        )
    assert response.status_code == 422, response.text
    assert "Invalid FASTA" in response.json()["detail"]
    prepare.assert_not_called()
    upload_csv.assert_not_called()
    upload_rows.assert_not_called()
    with Session(test_engine) as db:
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 0
        assert db.scalar(select(func.count()).select_from(DataTransfer)) == 0


@pytest.mark.parametrize("credits_enabled", [False, True])
@pytest.mark.parametrize("n_chains", [26, 27])
def test_bulk_launch_chain_limit(
    wisps_client, test_engine, mock_settings, credits_enabled, n_chains
):
    _add_bulk_prediction_workflow(test_engine)
    mock_settings.enable_credits = credits_enabled
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=100))
        db.commit()
    # The limit applies independently to each entry, rather than to the whole file.
    fasta = ">complex\n" + ":".join(["ACD"] * n_chains) + "\n>another\nACD"
    with (
        patch("app.routes.workflows.read_csv_from_s3") as read_csv,
        patch("app.services.data_movement.upload_csv_to_s3") as upload_csv,
        patch("app.routes.workflows.read_s3_file", return_value=fasta) as read_file,
        patch(
            "app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare
        ) as prepare,
        patch(
            "app.routes.workflows.ProteinFastaValidator.validate",
            wraps=ProteinFastaValidator.validate,
        ) as validate,
    ):
        _mock_bulk_prediction_staging(read_csv, upload_csv)
        response = wisps_client.post(
            "/api/workflows/launch",
            json={
                "launch": {"workflow": "bulk-prediction", "tool": "boltz"},
                "s3InputKey": "inputs/samplesheets/test.csv",
                "formData": BULK_FORM_DATA,
            },
        )
    read_file.assert_awaited_once()
    read_csv.assert_awaited_once()
    validate.assert_called_once_with(fasta, max_chains=26)
    if n_chains == 27:
        assert response.status_code == 422, response.text
        assert "at most 26 chains" in response.json()["detail"]
        prepare.assert_not_called()
        upload_csv.assert_not_called()
    else:
        assert response.status_code == 201, response.text
        prepare.assert_called_once()
        with Session(test_engine) as db:
            credit_cost = db.scalar(
                select(WorkflowRun.credit_cost).where(
                    WorkflowRun.id == UUID(response.json()["runId"])
                )
            )
            assert credit_cost == (2 if credits_enabled else None)


@pytest.mark.parametrize("credits_enabled", [False, True])
def test_interaction_screening_validates_without_bulk_chain_limit(
    wisps_client, test_engine, mock_settings, credits_enabled
):
    mock_settings.enable_credits = credits_enabled
    wisps_client.app.dependency_overrides[get_settings] = lambda: mock_settings
    with Session(test_engine) as db:
        db.execute(update(AppUser).where(AppUser.id == TEST_USER_ID).values(credit=100))
        db.commit()
    fasta = ">complex\n" + ":".join(["ACD"] * 27)
    with (
        patch("app.routes.workflows.read_csv_from_s3") as read_csv,
        patch("app.services.data_movement.upload_samplesheet_rows_to_s3") as upload_rows,
        patch("app.routes.workflows.read_s3_file", return_value=fasta) as read_file,
        patch(
            "app.routes.workflows.prepare_wisps_workflow", side_effect=_queue_job_for_route_prepare
        ),
        patch(
            "app.routes.workflows.ProteinFastaValidator.validate",
            wraps=ProteinFastaValidator.validate,
        ) as validate,
    ):
        _mock_interaction_screening_staging(read_csv, upload_rows)
        response = wisps_client.post(
            "/api/workflows/launch",
            json={
                "launch": {"workflow": "interaction-screening", "tool": "boltz"},
                "s3InputKey": "inputs/samplesheets/test.csv",
                "formData": IS_FORM_DATA,
            },
        )
    assert response.status_code == 201, response.text
    read_csv.assert_awaited_once()
    assert read_file.await_count == 2
    assert validate.call_count == 2
    validate.assert_called_with(fasta, max_chains=None)


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [(S3ConfigurationError("not configured"), 500), (S3ServiceError("unavailable"), 502)],
)
@pytest.mark.parametrize("failed_read", ["read_csv_from_s3", "read_s3_file"])
def test_wisps_validation_preserves_s3_errors(wisps_client, error, expected_status, failed_read):
    with (
        patch(
            "app.routes.workflows.read_csv_from_s3",
            return_value=[
                {"sequence": IS_QUERY_URI, "group": "g1"},
                {"sequence": IS_TARGET_URI, "group": "g2"},
            ],
        ),
        patch(f"app.routes.workflows.{failed_read}", side_effect=error),
        patch("app.routes.workflows.prepare_wisps_workflow") as prepare,
    ):
        response = wisps_client.post(
            "/api/workflows/launch",
            json={
                "launch": {"workflow": "interaction-screening", "tool": "boltz"},
                "s3InputKey": "inputs/samplesheets/test.csv",
                "formData": IS_FORM_DATA,
            },
        )
    assert response.status_code == expected_status, response.text
    prepare.assert_not_called()
