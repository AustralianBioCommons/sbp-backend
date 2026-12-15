import random
import uuid

from faker import Faker
from polyfactory.factories.dataclass_factory import DataclassFactory
from polyfactory.factories.sqlalchemy_factory import SQLAlchemyFactory
from polyfactory.fields import Ignore

from app.config import Settings
from app.db.models.backends import (
    BackendSelectionSettings,
    BackendWorkflowSettings,
    ComputeBackend,
    WorkflowRepoStatus,
)
from app.db.models.core import (
    AppUser,
    DataTransfer,
    RunInput,
    RunOutput,
    S3Object,
    Workflow,
    WorkflowRun,
)
from app.db.models.job_queue import QueuedJob
from app.db.models.system_status import SystemStatusCache, SystemStatusIncident
from app.schemas.backend import (
    BackendLaunchConfig,
    ComputeBackendName,
    DataTransferMode,
    RepositoryTransferMode,
)
from app.services.job_utils import UserJobListRow
from app.services.workflow_repo_staging import RepositoryPreparation

fake = Faker()


class SystemStatusIncidentFactory(SQLAlchemyFactory[SystemStatusIncident]):
    __check_model__ = False
    __set_relationships__ = False
    backend_id = None
    ended_at = None


class SystemStatusCacheFactory(SQLAlchemyFactory[SystemStatusCache]):
    __check_model__ = False
    __set_relationships__ = False


def random_auth0_id() -> str:
    return "auth0|" + "".join(random.choices("0123456789abcdef", k=24))


def biocommons_username() -> str:
    # Must pass regex ^[-_a-z0-9]+$ and length 3–128
    # Generate with some uuid at the end to ensure randomness - was having issues
    #   with tests intermittently failing
    username = (
        fake.first_name()
        + random.choice(list("-_"))
        + fake.last_name()
        + "-"
        + uuid.uuid4().hex[:8]
    )
    return username.lower()


class AppUserFactory(SQLAlchemyFactory[AppUser]):
    __check_model__ = False
    __set_relationships__ = False

    @staticmethod
    def auth0_user_id() -> str:
        return random_auth0_id()

    @staticmethod
    def email() -> str:
        return fake.email()

    @staticmethod
    def name() -> str:
        return fake.name()


class WorkflowFactory(SQLAlchemyFactory[Workflow]):
    __check_model__ = False
    __set_relationships__ = False
    config_path = "/test/workflow.config"
    prerun_script_path = None
    repo_staged_commit_sha = None
    repo_staging_status = None
    repo_gadi_path = None
    repo_staging_transfer_id = None
    repo_staging_error_message = None
    repo_staging_updated_at = None


class WorkflowRunFactory(SQLAlchemyFactory[WorkflowRun]):
    __check_model__ = False
    __set_relationships__ = False
    backend_id = None


class RunInputFactory(SQLAlchemyFactory[RunInput]):
    __check_model__ = False
    __set_relationships__ = False


class RunOutputFactory(SQLAlchemyFactory[RunOutput]):
    __check_model__ = False
    __set_relationships__ = False


class S3ObjectFactory(SQLAlchemyFactory[S3Object]):
    __check_model__ = False
    __set_relationships__ = False


class QueuedJobFactory(SQLAlchemyFactory[QueuedJob]):
    __check_model__ = False
    __set_relationships__ = False
    repository_transfer = RepositoryTransferMode.NATIVE
    repository_location = None
    repository_ready = True


class DataTransferFactory(SQLAlchemyFactory[DataTransfer]):
    __check_model__ = False
    __set_relationships__ = False
    recursive = False
    attempts = 0
    cleanup_attempts = 0


class UserJobListRowFactory(DataclassFactory[UserJobListRow]):
    __check_model__ = False

    @classmethod
    def build(cls, **kwargs):
        run = kwargs.pop("run", None)
        run_id = kwargs.pop("run_id", str(uuid.uuid4()))
        seqera_run_id = kwargs.pop("seqera_run_id", None)
        submitted_at = kwargs.pop("submitted_at", None)
        binder_name = kwargs.pop("binder_name", None)
        run_name = kwargs.pop("run_name", None)
        tool = kwargs.pop("tool", "Unknown")

        if run is None:
            run = WorkflowRunWithGadiFactory.build(
                seqera_run_id=seqera_run_id,
                binder_name=binder_name,
                run_name=run_name,
                submission_timestamp=submitted_at,
                submitted_form_data=None,
                work_dir=f"workdir-{run_id}",
                tool=None if tool == "Unknown" else tool,
            )
            run.metrics = None

        return UserJobListRow(
            run=run,
            run_id=run_id,
            seqera_run_id=seqera_run_id,
            workflow_type=kwargs.pop("workflow_type", "Unknown"),
            tool=tool,
            score=kwargs.pop("score", None),
            final_design_count=kwargs.pop("final_design_count", None),
            queued_status=kwargs.pop("queued_status", None),
        )


class ComputeBackendFactory(SQLAlchemyFactory[ComputeBackend]):
    __check_model__ = False
    __set_relationships__ = False
    seqera_workspace_id = "test_workspace_id"
    seqera_compute_env_id = "test_compute_env_id"
    base_work_dir = "/test/work/dir"
    env_prefix = "GADI_"
    project_id = "yz52"
    repository_transfer = RepositoryTransferMode.GLOBUS
    data_transfer = DataTransferMode.GLOBUS


class WorkflowRunWithGadiFactory(WorkflowRunFactory):
    __set_relationships__ = True
    owner = Ignore()
    workflow = Ignore()
    metrics = Ignore()
    inputs = Ignore()
    outputs = Ignore()
    data_transfers = Ignore()
    queued_jobs = Ignore()

    @classmethod
    def backend(cls) -> ComputeBackend:
        session = cls.__session__
        if session is not None:
            existing = ComputeBackend.get_by_name(session, ComputeBackendName.GADI)
            if existing is not None:
                return existing
        return ComputeBackendFactory.build(
            name=ComputeBackendName.GADI,
            enabled=True,
            service_usage_enabled=True,
            env_prefix="GADI_",
        )


class BackendSelectionSettingsFactory(SQLAlchemyFactory[BackendSelectionSettings]):
    __check_model__ = False
    __set_relationships__ = False
    key = BackendSelectionSettings.DEFAULT_KEY
    last_selected_id = None
    last_selected_at = None


class BackendWorkflowSettingsFactory(SQLAlchemyFactory[BackendWorkflowSettings]):
    __check_model__ = False
    __set_relationships__ = False


class WorkflowRepoStatusFactory(SQLAlchemyFactory[WorkflowRepoStatus]):
    __check_model__ = False
    __set_relationships__ = False
    transfer_id = None
    error_message = None


def build_backend_launch_kwargs(
    workflow_run: WorkflowRun, settings: Settings, config_path: str
) -> dict:
    """Build explicit backend inputs for executor tests, independently of environment loading."""
    backend = workflow_run.get_backend()
    backend.seqera_workspace_id = settings.seqera.work_space
    backend.seqera_compute_env_id = settings.seqera.compute_id
    backend.base_work_dir = settings.seqera.work_dir
    workflow_run.backend_id = backend.id
    workflow_run.workflow_id = workflow_run.workflow.id
    return {
        "backend": backend,
        "repository": RepositoryPreparation(
            backend.repository_transfer, "/test/checkouts/dev/sha/owner/repo", True
        ),
        "launch_config": BackendLaunchConfig(
            backend_id=backend.id,
            workflow_id=workflow_run.workflow_id,
            backend_name=backend.name,
            workspace_id=backend.seqera_workspace_id,
            compute_env_id=backend.seqera_compute_env_id,
            base_work_dir=backend.base_work_dir,
            config_path=config_path,
            ref_database_dir=workflow_run.workflow.ref_database,
            project_id=backend.project_id,
            repository_transfer=backend.repository_transfer,
            data_transfer=backend.data_transfer,
            globus=backend.get_globus_settings(),
        ),
    }
