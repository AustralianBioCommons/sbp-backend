"""Core database models for workflows and run metadata."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import UUID as PyUUID
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    update,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import INET, UUID
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from ...schemas.workflows.shared import (
    TERMINAL_SEQERA_STATUSES,
    PipelineStatus,
    ResultArchiveStatus,
)
from .. import Base

if TYPE_CHECKING:
    from .backends import ComputeBackend
    from .job_queue import QueuedJob

_InetType = Text().with_variant(INET(), "postgresql")


class AppUser(Base):
    __tablename__ = "app_users"

    id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    auth0_user_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    credit: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    credit_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    credit_updated_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Set the first time this user's token carries the SBP workflow-execution
    # role, when the one-time bundle grant is applied. Doubles as the "already
    # granted" flag so the grant never repeats, and as the eligibility filter
    # for the monthly credit refresh (refresh_user_credits), which only resets
    # credit for users who have been through this grant at least once.
    sbp_bundle_credit_granted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    workflow_runs: Mapped[list[WorkflowRun]] = relationship(back_populates="owner")


# Mirrors DataTransferStatus (defined further below) - kept as its own alias
# since a workflow's repo staging is a distinct cache concept, not a DataTransfer.
RepoStagingStatus = Literal["pending", "in_progress", "completed", "failed"]


class Workflow(Base):
    __tablename__ = "workflows"
    __table_args__ = (
        # At most one row per (name, tool) for workflows with tool-specific
        # configs (e.g. de-novo-design: bindcraft vs rfdiffusion).
        UniqueConstraint("name", "tool"),
        CheckConstraint(
            "(config_path IS NULL OR config_path LIKE 'https://%' OR config_path LIKE '/%')"
            " AND (prerun_script_path IS NULL"
            " OR prerun_script_path LIKE 'https://%'"
            " OR prerun_script_path LIKE '/%')",
            name="ck_workflows_config_path_format",
        ),
        CheckConstraint(
            "(config_path IS NULL OR config_path NOT LIKE '%token=%')"
            " AND (prerun_script_path IS NULL OR prerun_script_path NOT LIKE '%token=%')",
            name="ck_workflows_config_path_no_token",
        ),
        # At most one generic (tool-independent) row per name. sqlite_where is
        # needed alongside postgresql_where so the tests' SQLite schema (built
        # via Base.metadata.create_all) enforces the same partial uniqueness
        # as the Postgres migration; without it, SQLite silently drops the
        # WHERE clause and the index becomes a full unique constraint on name.
        Index(
            "uq_workflows_name_null_tool",
            "name",
            unique=True,
            postgresql_where=text("tool IS NULL"),
            sqlite_where=text("tool IS NULL"),
        ),
    )

    id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_url: Mapped[str] = mapped_column(Text, nullable=False)
    default_revision: Mapped[str] = mapped_column(Text, nullable=False)
    config_path: Mapped[str] = mapped_column(Text, nullable=False)
    prerun_script_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Cache of the most recently staged (repo_url, default_revision) commit on
    # Gadi, shared across every run of this workflow
    repo_staged_commit_sha: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_staging_status: Mapped[RepoStagingStatus | None] = mapped_column(
        String(length=20), nullable=True
    )
    repo_gadi_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Holds Globus's submission id until submission succeeds, then the real
    # Globus task id thereafter - same reuse trick as DataTransfer.transfer_id.
    repo_staging_transfer_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_staging_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_staging_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Base directory of the reference database this workflow's prerun script
    # should export as PF_DB_BASE_DIR when launching, e.g. /path/to/mini_dbs
    ref_database: Mapped[str | None] = mapped_column(Text, nullable=True)

    runs: Mapped[list[WorkflowRun]] = relationship(back_populates="workflow")


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (UniqueConstraint("seqera_run_id"),)

    id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    backend_id: Mapped[PyUUID | None] = mapped_column(
        ForeignKey("compute_backend.id"), nullable=True
    )
    workflow_id: Mapped[PyUUID | None] = mapped_column(ForeignKey("workflows.id"))
    owner_user_id: Mapped[PyUUID] = mapped_column(ForeignKey("app_users.id"), nullable=False)
    seqera_run_id: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    binder_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    sample_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_form_data: Mapped[dict[str, object] | None] = mapped_column(JSON, nullable=True)
    work_dir: Mapped[str] = mapped_column(Text, nullable=False)
    launch_ip: Mapped[str | None] = mapped_column(_InetType, nullable=True)
    submission_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    tool: Mapped[str | None] = mapped_column(Text, nullable=True)
    service_usage: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The SBP credit cost actually charged at launch (see launch_credit_cost),
    # persisted rather than recomputed later so it reflects exactly what was
    # deducted even if the credit formula changes afterwards. None when the
    # run was uncosted (credits disabled, or its quantity wasn't available).
    credit_cost: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    seqera_final_status: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    sync_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    result_archive_status: Mapped[ResultArchiveStatus] = mapped_column(
        SAEnum(
            ResultArchiveStatus,
            name="result_archive_status",
            values_callable=lambda members: [member.value for member in members],
            validate_strings=True,
        ),
        nullable=False,
        server_default=ResultArchiveStatus.PENDING.value,
    )
    result_archive_s3_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    result_archive_timestamp: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    owner: Mapped[AppUser] = relationship(back_populates="workflow_runs")
    workflow: Mapped[Workflow | None] = relationship(back_populates="runs")
    backend: Mapped[ComputeBackend | None] = relationship()
    metrics: Mapped[RunMetric | None] = relationship(back_populates="run", uselist=False)
    inputs: Mapped[list[RunInput]] = relationship(back_populates="run")
    outputs: Mapped[list[RunOutput]] = relationship(back_populates="run")
    data_transfers: Mapped[list[DataTransfer]] = relationship(back_populates="workflow_run")
    queued_jobs: Mapped[list[QueuedJob]] = relationship(back_populates="workflow_run")

    def get_backend(self) -> ComputeBackend:
        """Return the assigned backend, raising if the run has no backend."""
        if self.backend is None:
            raise ValueError(f"Workflow run {self.id} has no assigned compute backend")
        return self.backend

    def get_backend_or_raise(self) -> ComputeBackend:
        """Return the assigned backend or raise HTTP 500 for an invalid run."""
        try:
            return self.get_backend()
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)
            ) from exc

    def get_queued_job(self, session: Session):
        """Get the latest queued job for this workflow run."""
        from app.db.models.job_queue import QueuedJob

        return (
            session.query(QueuedJob)
            .filter(QueuedJob.workflow_run_id == self.id)
            .order_by(QueuedJob.queued_at.desc())
            .first()
        )

    def is_fully_synced(self) -> bool:
        seqera_complete = self.is_seqera_finalized()
        sync_complete = self.sync_completed_at is not None
        return seqera_complete and sync_complete

    def mark_results_synced(self, session: Session, completed_at: datetime) -> None:
        """Record the new result version and queue its archive in the same update."""
        session.execute(
            update(WorkflowRun)
            .where(WorkflowRun.id == self.id)
            .values(
                sync_completed_at=completed_at,
                result_archive_status=ResultArchiveStatus.PENDING,
                result_archive_s3_key=None,
                result_archive_timestamp=None,
            )
        )

    @classmethod
    def release_stale_result_archives(cls, session: Session, *, started_before: datetime) -> None:
        """
        Reset archive builds that are too old/have gone stale
        """
        session.execute(
            update(cls)
            .where(
                cls.result_archive_status == ResultArchiveStatus.BUILDING,
                cls.result_archive_timestamp < started_before,
            )
            .values(
                result_archive_status=ResultArchiveStatus.PENDING,
                result_archive_timestamp=None,
            )
            .execution_options(synchronize_session="fetch")
        )

    def is_seqera_finalized(self) -> bool:
        if self.seqera_final_status is None:
            return False
        return self.seqera_final_status.upper() in TERMINAL_SEQERA_STATUSES

    def is_syncing_results(self) -> bool:
        if self.seqera_final_status is None:
            return False
        return (
            self.seqera_final_status == PipelineStatus.SUCCEEDED.value
            and self.sync_completed_at is None
        )

    @property
    def results_sync_status(self):
        """
        Simple sync status to report to frontend
        """
        if self.seqera_final_status == PipelineStatus.SUCCEEDED.value:
            if self.sync_completed_at is None:
                return "syncing"
            has_permanently_failed_output = any(
                transfer.provider == "globus"
                and transfer.direction == "output"
                and transfer.status == "failed"
                for transfer in self.data_transfers
            )
            return "partial" if has_permanently_failed_output else "ready"
        if self.is_seqera_finalized():
            # Run finished without succeeding (failed/cancelled/unknown) - results will
            # never sync, so don't report "syncing" forever.
            return "cancelled"
        return "syncing"


class S3Object(Base):
    __tablename__ = "s3_objects"
    __table_args__ = (UniqueConstraint("URI"),)

    object_key: Mapped[str] = mapped_column(Text, primary_key=True)
    uri: Mapped[str] = mapped_column("URI", Text, nullable=False)
    version_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    run_inputs: Mapped[list[RunInput]] = relationship(back_populates="s3_object")
    run_outputs: Mapped[list[RunOutput]] = relationship(back_populates="s3_object")


class RunInput(Base):
    __tablename__ = "run_inputs"
    __table_args__ = (
        PrimaryKeyConstraint("run_id", "s3_object_id"),
        UniqueConstraint("data_transfer_id"),
    )

    run_id: Mapped[PyUUID] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    s3_object_id: Mapped[str] = mapped_column(ForeignKey("s3_objects.object_key"), nullable=False)
    data_transfer_id: Mapped[PyUUID | None] = mapped_column(
        ForeignKey("data_transfers.id"), nullable=True
    )

    run: Mapped[WorkflowRun] = relationship(back_populates="inputs")
    s3_object: Mapped[S3Object] = relationship(back_populates="run_inputs")
    data_transfer: Mapped[DataTransfer | None] = relationship(back_populates="run_input")


class RunOutput(Base):
    __tablename__ = "run_outputs"
    # Not unique on data_transfer_id: one recursive Globus folder transfer
    # brings in many output files, and each links back to it.
    __table_args__ = (PrimaryKeyConstraint("run_id", "s3_object_id"),)

    run_id: Mapped[PyUUID] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    s3_object_id: Mapped[str] = mapped_column(ForeignKey("s3_objects.object_key"), nullable=False)
    data_transfer_id: Mapped[PyUUID | None] = mapped_column(
        ForeignKey("data_transfers.id"), nullable=True
    )

    run: Mapped[WorkflowRun] = relationship(back_populates="outputs")
    s3_object: Mapped[S3Object] = relationship(back_populates="run_outputs")
    data_transfer: Mapped[DataTransfer | None] = relationship(back_populates="run_outputs")


class RunMetric(Base):
    __tablename__ = "run_metrics"

    run_id: Mapped[PyUUID] = mapped_column(ForeignKey("workflow_runs.id"), primary_key=True)
    max_score: Mapped[float | None] = mapped_column(Numeric(8, 2), nullable=True)
    final_design_count: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    run: Mapped[WorkflowRun] = relationship(back_populates="metrics")


DataTransferDirection = Literal["input", "output"]
# Driven by app/services/globus_transfer.py for provider="globus" rows.
DataTransferStatus = Literal["pending", "in_progress", "completed", "failed"]
# Mirrors DataTransferStatus - kept as its own alias since cleanup is a
# distinct lifecycle on the same row, not the transfer's own status.
DataCleanupStatus = Literal["pending", "in_progress", "completed", "failed"]


class DataTransfer(Base):
    """
    Records a single data transfer (upload/download) performed as part of a
    workflow run. ``provider`` identifies which backend performed the
    transfer (e.g. "s3", "globus"), so new providers can be supported without
    schema changes.
    """

    __tablename__ = "data_transfers"

    id: Mapped[PyUUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid4)
    workflow_run_id: Mapped[PyUUID] = mapped_column(ForeignKey("workflow_runs.id"), nullable=False)
    direction: Mapped[DataTransferDirection] = mapped_column(String(length=10), nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    source_location: Mapped[str] = mapped_column(Text, nullable=False)
    destination_location: Mapped[str] = mapped_column(Text, nullable=False)
    recursive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Before submission succeeds, holds Globus's submission id (an idempotency
    # key generated up front so a crash-and-retry doesn't double-submit);
    # overwritten with the real Globus task id once submission succeeds, which
    # is what's used to poll status thereafter.
    transfer_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[DataTransferStatus] = mapped_column(
        String(length=20), nullable=False, default="pending"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(tz=UTC),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # NULL means "not applicable yet": every input-direction row, and
    # output-direction rows that haven't completed their S3 transfer. Set to
    # "pending" once an output transfer completes, so its Gadi source gets
    # deleted via a Globus delete task (see services/globus_transfer.py).
    cleanup_status: Mapped[DataCleanupStatus | None] = mapped_column(
        String(length=20), nullable=True
    )
    # Same submission-id-then-task-id reuse trick as transfer_id, but for the
    # Globus delete task.
    cleanup_transfer_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleanup_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleanup_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    workflow_run: Mapped[WorkflowRun] = relationship(back_populates="data_transfers")
    run_input: Mapped[RunInput | None] = relationship(back_populates="data_transfer")
    run_outputs: Mapped[list[RunOutput]] = relationship(back_populates="data_transfer")

    def covers(self, uri: str) -> bool:
        """Whether ``uri`` was delivered by this transfer: its exact
        destination, or anything under its destination folder if recursive."""
        if self.destination_location == uri:
            return True
        return self.recursive and uri.startswith(self.destination_location.rstrip("/") + "/")

    def reset_to_pending(self, session: Session, commit: bool = True):
        """
        Reset a transfer to pending so it gets attempted again, with a fresh
        retry budget.
        """
        now = datetime.now(UTC)
        self.status = "pending"
        self.transfer_id = None
        self.error_message = None
        self.attempts = 0
        self.updated_at = now
        session.add(self)
        if commit:
            session.commit()

    def reset_cleanup_to_pending(self, session: Session, commit: bool = True):
        """
        Reset a failed Gadi cleanup (post-transfer delete) to pending so it
        gets attempted again, with a fresh retry budget. Leaves ``status``
        alone - the underlying transfer is still "completed".
        """
        self.cleanup_status = "pending"
        self.cleanup_transfer_id = None
        self.cleanup_error_message = None
        self.cleanup_attempts = 0
        self.updated_at = datetime.now(UTC)
        session.add(self)
        if commit:
            session.commit()
