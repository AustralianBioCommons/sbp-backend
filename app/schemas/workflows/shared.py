"""Pydantic models and enums shared across workflow endpoints (not specific to
any single workflow: launch/cancel, job listing, results, and file uploads)."""

from __future__ import annotations

import base64
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

WorkflowName = Literal[
    "single-prediction", "de-novo-design", "bulk-prediction", "interaction-screening"
]
WorkflowTool = Literal["alphafold2", "bindcraft", "boltz", "colabfold", "rfdiffusion"]


class PipelineStatus(StrEnum):
    """Pipeline status values from Seqera Platform."""

    SUBMITTED = "SUBMITTED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


class UIStatus(StrEnum):
    """User-facing status values for the frontend."""

    IN_QUEUE = "In queue"
    IN_PROGRESS = "In progress"
    COMPLETED = "Completed"
    FAILED = "Failed"
    STOPPED = "Stopped"


class ResultArchiveStatus(StrEnum):
    """Status of ZIP archive results."""

    PENDING = "pending"
    BUILDING = "building"
    READY = "ready"
    FAILED = "failed"


def map_pipeline_status_to_ui(pipeline_status: str) -> str:
    """Map Seqera pipeline status to UI-friendly status."""
    status_mapping = {
        PipelineStatus.SUBMITTED.value: UIStatus.IN_QUEUE.value,
        PipelineStatus.RUNNING.value: UIStatus.IN_PROGRESS.value,
        PipelineStatus.SUCCEEDED.value: UIStatus.COMPLETED.value,
        PipelineStatus.FAILED.value: UIStatus.FAILED.value,
        # Live UNKNOWN is usually transient - the run is still being tracked.
        PipelineStatus.UNKNOWN.value: UIStatus.IN_PROGRESS.value,
        PipelineStatus.CANCELLED.value: UIStatus.STOPPED.value,
    }
    return status_mapping.get(pipeline_status, UIStatus.FAILED.value)


class WorkflowLaunchForm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow: WorkflowName = Field(..., description="Workflow name")
    tool: WorkflowTool = Field(..., description="Requested tool name")
    configProfiles: list[str] = Field(
        default_factory=list, description="Profiles that customize the workflow"
    )
    runName: str | None = Field(default=None, description="Human-readable workflow run name")
    paramsText: str | None = Field(default=None, description="YAML-style parameter overrides")

    @field_validator("tool", "workflow")
    @classmethod
    def validate_tool(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("This field is required")
        return stripped


class WorkflowFormData(BaseModel):
    """
    Model for form data submitted by the frontend - this will
    be different for each model, and may include additional fields.
    """

    # Allow extra fields to be included in the form data
    model_config = ConfigDict(extra="allow")

    @property
    def extra_fields(self) -> dict[str, Any]:
        return self.model_extra or {}

    workflow: WorkflowName = Field(..., description="Workflow name")
    tool: WorkflowTool = Field(..., description="Requested tool name")
    configProfiles: list[str] = Field(
        default_factory=list, description="Profiles that customize the workflow"
    )
    runName: str | None = Field(default=None, description="Human-readable workflow run name")
    paramsText: str | None = Field(default=None, description="YAML-style parameter overrides")
    sample_id: str | None = Field(default=None, description="Sample ID for the workflow run")


class WorkflowUserDetails(BaseModel):
    """
    Details recorded in workflow runs - required by compute providers
    """

    user_email: str = Field(..., description="Email address of the user")
    ip_address: str = Field(..., description="IP address of the user")

    def get_encoded_account_details(self) -> str:
        """Return the `-A` account string for cluster job submission.

        Encodes email and IP as base64 (colon-joined) so the account string
        never leaks the user's raw email/IP into cluster logs or job metadata.
        """
        encoded_email = base64.b64encode(self.user_email.encode()).decode()
        if not self.ip_address:
            return encoded_email
        encoded_ip = base64.b64encode(self.ip_address.encode()).decode()
        return f"{encoded_email}:{encoded_ip}"


class WorkflowLaunchPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    launch: WorkflowLaunchForm
    s3InputKey: str = Field(
        ...,
        description="S3 object key for the workflow input CSV samplesheet",
    )
    formData: WorkflowFormData = Field(
        ...,
        description="Form data submitted for the workflow run",
    )


class WorkflowLaunchResponse(BaseModel):
    message: str
    runId: str
    status: str
    submitTime: datetime


class CancelWorkflowResponse(BaseModel):
    message: str
    runId: str
    status: str


class RunInfo(BaseModel):
    id: str
    run: str
    workflow: str
    status: str
    date: str
    cancel: str


class ListRunsResponse(BaseModel):
    runs: list[RunInfo]
    total: int
    limit: int
    offset: int


class LaunchLogs(BaseModel):
    truncated: bool
    entries: list[str]
    rewindToken: str
    forwardToken: str
    pending: bool
    message: str
    downloads: list[dict[str, str]] = Field(default_factory=list)


class LaunchDetails(BaseModel):
    requiresAttention: bool
    status: str
    ownerId: int
    repository: str
    id: str
    submit: str
    start: str
    complete: str
    dateCreated: str
    lastUpdated: str
    runName: str
    sessionId: str
    profile: str
    workDir: str
    commitId: str
    userName: str
    scriptId: str
    revision: str
    commandLine: str
    projectName: str
    scriptName: str
    launchId: str
    configFiles: list[str]
    params: dict[str, str]


class DatasetUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    formData: dict[str, Any]
    workflow: str | None = Field(
        default=None,
        description="Workflow name, e.g. 'de-novo-design' — scopes workflow-specific "
        "samplesheet derivations (see upload_csv_to_s3). Omitted by callers that don't "
        "need one.",
    )
    tool: str | None = Field(
        default=None,
        description="Tool within the workflow, e.g. 'bindcraft' — some derivations "
        "apply to one tool only within a shared workflow (e.g. de-novo-design covers "
        "both bindcraft and rfdiffusion). Omitted by callers that don't need one.",
    )

    @field_validator("formData")
    @classmethod
    def validate_form_data(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("formData cannot be empty")
        return value


class DatasetUploadResponse(BaseModel):
    message: str
    datasetId: str
    success: bool
    splitOutputDir: str | None = None
    details: dict[str, Any] | None = None


class S3DatasetUploadResponse(BaseModel):
    message: str
    s3Key: str
    s3Uri: str
    success: bool
    splitOutputDir: str | None = None


class RunInputPresignedUrlResponse(BaseModel):
    runId: str
    s3Key: str
    presignedUrl: str


class PdbUploadResponse(BaseModel):
    """Response model for PDB file upload."""

    message: str
    success: bool
    fileId: str = Field(..., description="S3 file key/identifier")
    fileName: str = Field(..., description="Original filename")
    s3Uri: str = Field(..., description="Full S3 URI (s3://bucket/key) for dataset creation")
    details: dict[str, Any] | None = Field(default=None, description="Additional upload details")


class FastaUploadResponse(BaseModel):
    """Response model for FASTA file upload."""

    message: str
    success: bool
    fileId: str = Field(..., description="S3 file key/identifier")
    fileName: str = Field(..., description="Original filename")
    s3Uri: str = Field(..., description="Full S3 URI (s3://bucket/key)")
    presignedUrl: str = Field(..., description="Pre-signed HTTPS URL for the FASTA file")
    details: dict[str, Any] | None = Field(default=None, description="Additional upload details")


class JobListItem(BaseModel):
    """Individual job item in the job listing."""

    id: str = Field(..., description="Workflow run ID")
    seqeraRunId: str | None = Field(None, description="Seqera run ID")
    jobName: str = Field(..., description="Human-readable job name")
    workflow: str = Field(..., description="Workflow name from the workflows table")
    tool: str = Field(..., description="Tool used (e.g., BindCraft)")
    status: str = Field(..., description="UI-friendly status (e.g., Completed, In progress)")
    submittedAt: datetime = Field(..., description="Submission date and time")
    score: float | None = Field(None, description="Job score/metric")
    finalDesignCount: int | None = Field(None, description="Number of final designs")


class JobListResponse(BaseModel):
    """Paginated response for job listing."""

    jobs: list[JobListItem] = Field(default_factory=list, description="List of jobs")
    total: int = Field(..., description="Total number of jobs matching the criteria")
    limit: int = Field(..., description="Maximum number of items per page")
    offset: int = Field(..., description="Number of items skipped")
    seqeraUnavailable: bool = Field(
        False,
        description="True when Seqera could not be reached; job status and logs will be unavailable",
    )


class JobDetailsResponse(BaseModel):
    """Detailed response for a single job."""

    id: str = Field(..., description="Workflow run ID")
    jobName: str = Field(..., description="Human-readable job name")
    workflow: str = Field(..., description="Workflow name from the workflows table")
    tool: str = Field(..., description="Tool used (e.g., BindCraft); 'Unknown' if not recorded")
    status: str = Field(..., description="UI-friendly status")
    submittedAt: datetime = Field(..., description="Submission date and time")
    score: float | None = Field(None, description="Job score/metric")
    finalDesignCount: int | None = Field(None, description="Number of final designs")


class JobSettingParamsResponse(BaseModel):
    """Submitted form settings for a job result view."""

    runId: str
    settingParams: dict[str, Any] | None = None


class ResultLogEntry(BaseModel):
    """Frontend-friendly representation of a single log line."""

    index: int
    raw: str
    message: str
    level: str = "INFO"
    timestamp: str | None = None


class ResultLogsResponse(BaseModel):
    """Workflow logs for a result view."""

    runId: str
    truncated: bool
    pending: bool
    message: str
    rewindToken: str
    forwardToken: str
    downloads: list[dict[str, str]] = Field(default_factory=list)
    entries: list[str] = Field(default_factory=list)
    formattedEntries: list[ResultLogEntry] = Field(default_factory=list)


class ResultDownloadItem(BaseModel):
    """Single pre-signed download link for a result artifact."""

    label: str
    key: str
    url: str
    category: str


class ResultDownloadsResponse(BaseModel):
    """Download links for result artifacts."""

    runId: str
    resultsSyncStatus: str = "ready"
    downloadAllStatus: ResultArchiveStatus = ResultArchiveStatus.PENDING
    downloads: list[ResultDownloadItem] = Field(default_factory=list)
    # Categories bundled as a single zip instead of listed individually
    zipCategories: list[str] = Field(default_factory=list)


class ResultSnapshotsResponse(BaseModel):
    """Snapshot download links for a result view."""

    runId: str
    resultsSyncStatus: str = "ready"
    snapshots: list[ResultDownloadItem] = Field(default_factory=list)


class ResultReportResponse(BaseModel):
    """Primary HTML report link for a result view."""

    runId: str
    resultsSyncStatus: str = "ready"
    report: ResultDownloadItem | None = None


class DeleteJobResponse(BaseModel):
    """Response for single job deletion."""

    runId: str
    deleted: bool
    cancelledBeforeDelete: bool = False
    message: str


class BulkDeleteJobsRequest(BaseModel):
    """Request payload for bulk job deletion."""

    runIds: list[str] = Field(..., min_length=1)


class BulkDeleteJobsResponse(BaseModel):
    """Response for bulk job deletion."""

    deleted: list[str] = Field(default_factory=list)
    failed: dict[str, str] = Field(default_factory=dict)


TERMINAL_SEQERA_STATUSES = frozenset(
    {
        PipelineStatus.SUCCEEDED.value,
        PipelineStatus.FAILED.value,
        PipelineStatus.CANCELLED.value,
        # Only stored once polling gives up (see MAX_SEQERA_UNKNOWN_ATTEMPTS)
        PipelineStatus.UNKNOWN.value,
    }
)

# Consecutive UNKNOWN polls before a run's status is recorded as final UNKNOWN.
MAX_SEQERA_UNKNOWN_ATTEMPTS = 5

# UI statuses that only exist between "submitted to Seqera" and "terminal" - not
# persisted anywhere, so filtering on them requires a live Seqera lookup and can't
# be expressed as a DB query.
LIVE_ONLY_UI_STATUSES = frozenset({UIStatus.IN_QUEUE.value, UIStatus.IN_PROGRESS.value})


class WispsInputInfo(BaseModel):
    fasta_entry_lengths: list[int] | None = None
    query_lengths: list[int] | None = None
    target_lengths: list[int] | None = None
