from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from botocore.response import StreamingBody
from fastapi.security import HTTPAuthorizationCredentials
from pytest_mock import MockerFixture

from app.db.models.backends import ComputeBackend
from app.db.models.core import AppUser
from app.routes.dependencies import get_current_user_id
from app.scheduler import jobs as scheduler_jobs
from app.scheduler import result_archive
from app.schemas.backend import ComputeBackendName
from app.schemas.workflows.shared import ResultArchiveStatus
from app.services.s3 import S3ServiceError
from app.services.seqera import WorkflowLaunchResult
from tests.datagen import (
    AppUserFactory,
    ComputeBackendFactory,
    DataTransferFactory,
    QueuedJobFactory,
    RunOutputFactory,
    S3ObjectFactory,
    WorkflowFactory,
    WorkflowRunFactory,
)


def _get_db_override(db):
    def _get_db():
        yield db

    return _get_db


async def _failing_launch(**_kwargs):
    raise RuntimeError("Seqera launch failed")


def _create_queued_job(
    *,
    attempts: int = 0,
    workflow_name: str = "de-novo-design",
    tool: str | None = None,
    status: str = "launching",
    next_attempt_at: datetime | None = None,
):
    next_attempt_at = next_attempt_at or datetime.now(UTC)
    user = AppUserFactory.create_sync()
    workflow = WorkflowFactory.create_sync(name=workflow_name)
    backend = ComputeBackend.get_by_name(ComputeBackendFactory.__session__, ComputeBackendName.GADI)
    if backend is None:
        backend = ComputeBackendFactory.create_sync(name=ComputeBackendName.GADI, enabled=True)
    workflow_run = WorkflowRunFactory.create_sync(
        owner=user,
        backend=backend,
        workflow=workflow,
        work_dir=f"/work/{workflow_name}-{attempts}-{uuid4()}",
        seqera_run_id=None,
        tool=tool,
    )
    return QueuedJobFactory.create_sync(
        workflow_run=workflow_run,
        workflow=workflow,
        launch_payload={},
        status=status,
        attempts=attempts,
        error=None,
        submitted_at=None,
        last_attempt_at=None,
        next_attempt_at=next_attempt_at,
    )


def test_with_scheduler_db_session_closes_db_dependency(monkeypatch):
    session = object()
    closed = []
    seen_sessions = []

    def _get_db():
        try:
            yield session
        finally:
            closed.append(True)

    @scheduler_jobs.with_scheduler_db_session
    def _job(*, db_session):
        seen_sessions.append(db_session)
        return "done"

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db)

    assert _job() == "done"
    assert seen_sessions == [session]
    assert closed == [True]


def test_with_scheduler_db_session_closes_db_dependency_on_error(monkeypatch):
    session = object()
    closed = []

    def _get_db():
        try:
            yield session
        finally:
            closed.append(True)

    @scheduler_jobs.with_scheduler_db_session
    def _job(*, db_session):
        assert db_session is session
        raise RuntimeError("job failed")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db)

    with pytest.raises(RuntimeError, match="job failed"):
        _job()

    assert closed == [True]


def test_is_seqera_api_available_returns_health_status(test_db, monkeypatch):
    async def _healthy_status(_db, **_kwargs):
        return SimpleNamespace(overall_status="healthy")

    async def _unhealthy_status(_db, **_kwargs):
        return SimpleNamespace(overall_status="degraded")

    monkeypatch.setattr(scheduler_jobs.health, "get_system_status", _healthy_status)
    assert scheduler_jobs.is_seqera_api_available(test_db) is True

    monkeypatch.setattr(scheduler_jobs.health, "get_system_status", _unhealthy_status)
    assert scheduler_jobs.is_seqera_api_available(test_db) is False


def test_is_seqera_api_available_uses_cached_status_without_probing(test_db, monkeypatch):
    """A warm cache short-circuits before any live probe runs."""

    async def _boom(_db, **_kwargs):
        raise AssertionError("get_system_status should not be called when the cache is warm")

    monkeypatch.setattr(scheduler_jobs.health, "get_system_status", _boom)
    monkeypatch.setattr(
        scheduler_jobs.health,
        "get_cached_system_status",
        lambda _db, **_kwargs: SimpleNamespace(overall_status="healthy"),
    )
    assert scheduler_jobs.is_seqera_api_available(test_db) is True

    monkeypatch.setattr(
        scheduler_jobs.health,
        "get_cached_system_status",
        lambda _db, **_kwargs: SimpleNamespace(overall_status="degraded"),
    )
    assert scheduler_jobs.is_seqera_api_available(test_db) is False


def test_is_seqera_api_available_skip_health_gate_bypasses_probes(
    test_db, mock_settings, monkeypatch
):
    """SEQERA_SKIP_HEALTH_GATE short-circuits before any Seqera probe runs -
    for local testing when Seqera/the compute env can't be reached at all."""

    async def _boom(_db, **_kwargs):
        raise AssertionError("get_system_status should not be called when the gate is skipped")

    monkeypatch.setattr(scheduler_jobs.health, "get_system_status", _boom)
    mock_settings.seqera.skip_health_gate = True

    assert scheduler_jobs.is_seqera_api_available(test_db, settings=mock_settings) is True


def test_refresh_seqera_health_status_dry_run_does_not_probe(test_db, monkeypatch):
    async def _boom(_db, **_kwargs):
        raise AssertionError("refresh_db_cache should not run during a dry run")

    monkeypatch.setattr(scheduler_jobs.health, "refresh_db_cache", _boom)

    scheduler_jobs.refresh_seqera_health_status(dry_run=True, db_session=test_db)


def test_refresh_seqera_health_status_refreshes_the_cache(test_db, monkeypatch):
    calls = []

    async def _fake_refresh_db_cache(_db, **kwargs):
        calls.append(kwargs.get("settings"))
        return SimpleNamespace(overall_status="healthy")

    monkeypatch.setattr(scheduler_jobs.health, "get_system_status", _fake_refresh_db_cache)

    scheduler_jobs.refresh_seqera_health_status(db_session=test_db)

    assert len(calls) == 1


def test_refresh_gadi_pbs_jobs_dry_run_does_not_sync(monkeypatch, test_db):
    def _boom(**_kwargs):
        raise AssertionError("sync_gadi_pbs_jobs should not run during a dry run")

    monkeypatch.setattr(scheduler_jobs.globus_transfer, "sync_gadi_pbs_jobs", _boom)

    scheduler_jobs.refresh_gadi_pbs_jobs(dry_run=True, db_session=test_db)


def test_refresh_gadi_pbs_jobs_submits_transfer(monkeypatch, test_db, default_backend):
    calls = []
    monkeypatch.setattr(
        scheduler_jobs.globus_transfer,
        "sync_gadi_pbs_jobs",
        lambda **kwargs: calls.append(kwargs["globus_settings"]),
    )

    scheduler_jobs.refresh_gadi_pbs_jobs(db_session=test_db)

    assert len(calls) == 1
    assert calls[0] == default_backend.get_globus_settings()


@pytest.mark.parametrize("present", [False, True])
def test_refresh_gadi_pbs_jobs_skips_absent_or_disabled_backend(
    test_db, persistent_models, mocker, present
):
    from tests.datagen import ComputeBackendFactory

    if present:
        ComputeBackendFactory.create_sync(name="gadi", enabled=False, env_prefix="UNCONFIGURED_")
    sync = mocker.patch.object(scheduler_jobs.globus_transfer, "sync_gadi_pbs_jobs")
    scheduler_jobs.refresh_gadi_pbs_jobs(db_session=test_db)
    sync.assert_not_called()


def test_launch_job_skips_when_seqera_unavailable(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job()
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: False)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert queued_job.attempts == 0
    assert queued_job.status == "launching"
    assert queued_job.last_attempt_at is None
    assert queued_job.next_attempt_at is not None
    next_attempt_at = queued_job.next_attempt_at
    if next_attempt_at.tzinfo is None:
        next_attempt_at = next_attempt_at.replace(tzinfo=UTC)
    assert next_attempt_at <= datetime.now(UTC)


def test_launch_job_ignores_missing_job(test_db, monkeypatch):
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)

    scheduler_jobs.launch_job(uuid4())


def test_launch_job_ignores_job_that_is_no_longer_launching(
    test_db, persistent_models, monkeypatch
):
    queued_job = _create_queued_job(status="cancelled")
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-123", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert calls == []
    assert queued_job.status == "cancelled"
    assert queued_job.attempts == 0


def test_launch_job_ignores_launch_reservation_that_is_not_due(
    test_db, persistent_models, monkeypatch
):
    queued_job = _create_queued_job(next_attempt_at=datetime.now(UTC) + timedelta(minutes=5))
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-123", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert calls == []
    assert queued_job.status == "launching"
    assert queued_job.attempts == 0


def test_launch_job_submits_successful_proteindj_job(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job()
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-123", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is False
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id == "seqera-run-123"
    assert queued_job.attempts == 1
    assert queued_job.status == "submitted"
    assert queued_job.submitted_at is not None
    assert queued_job.last_attempt_at == queued_job.submitted_at
    assert queued_job.next_attempt_at is None
    assert queued_job.error is None


def test_launch_job_dry_run_does_not_update_job(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job()
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-123", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id, dry_run=True)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is True
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id is None
    assert queued_job.attempts == 0
    assert queued_job.status == "launching"
    assert queued_job.submitted_at is None
    assert queued_job.last_attempt_at is None
    assert queued_job.next_attempt_at is not None


def test_launch_job_dispatches_proteindj_for_rfdiffusion_tool(
    test_db, persistent_models, monkeypatch
):
    queued_job = _create_queued_job(tool="rfdiffusion")
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-rfd", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is False
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id == "seqera-run-rfd"
    assert queued_job.status == "submitted"


def test_launch_job_dispatches_proteindj_for_bindcraft_tool(
    test_db, persistent_models, monkeypatch
):
    """The BindCraft tool also dispatches through the proteindj executor now."""
    queued_job = _create_queued_job(tool="bindcraft")
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return WorkflowLaunchResult(workflow_id="seqera-run-bc", status="submitted")

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is False
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id == "seqera-run-bc"
    assert queued_job.status == "submitted"


def test_launch_job_dispatches_wisps_workflows(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job(workflow_name="interaction-screening")
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_wisps_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is False
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id is None
    assert queued_job.status == "submitted"


def test_launch_job_dispatches_proteinfold_workflows(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job(workflow_name="single-prediction")
    calls = []

    async def _successful_launch(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteinfold_workflow", _successful_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert len(calls) == 1
    assert calls[0]["queued_job"] is queued_job
    assert calls[0]["dry_run"] is False
    assert calls[0]["settings"] is scheduler_jobs.get_settings()
    assert queued_job.workflow_run.seqera_run_id is None
    assert queued_job.status == "submitted"


def test_launch_job_rejects_unsupported_workflow(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job(workflow_name="unsupported-workflow")
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)

    with pytest.raises(ValueError, match="Unsupported workflow"):
        scheduler_jobs.launch_job(queued_job.id)


def test_launch_job_dry_run_failure_does_not_update_job(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job()
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _failing_launch)

    scheduler_jobs.launch_job(queued_job.id, dry_run=True)

    test_db.refresh(queued_job)
    assert queued_job.attempts == 0
    assert queued_job.status == "launching"
    assert queued_job.error is None
    assert queued_job.last_attempt_at is None
    assert queued_job.next_attempt_at is not None


def test_launch_job_counts_failed_attempt_and_schedules_retry(
    test_db, persistent_models, monkeypatch
):
    queued_job = _create_queued_job()
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _failing_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert queued_job.attempts == 1
    assert queued_job.status == "pending"
    assert queued_job.error == "Seqera launch failed"
    assert queued_job.last_attempt_at is not None
    assert queued_job.next_attempt_at is not None
    delay = queued_job.next_attempt_at - queued_job.last_attempt_at
    assert (
        timedelta(seconds=scheduler_jobs.RETRY_DELAY_BASE)
        <= delay
        <= timedelta(
            seconds=scheduler_jobs.RETRY_DELAY_BASE + scheduler_jobs.RETRY_DELAY_JITTER_SECONDS
        )
    )


def test_launch_job_marks_failed_after_max_failed_attempts(test_db, persistent_models, monkeypatch):
    queued_job = _create_queued_job(attempts=scheduler_jobs.LAUNCH_MAX_ATTEMPTS - 1)
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    monkeypatch.setattr(scheduler_jobs, "is_seqera_api_available", lambda _db, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "is_backend_available", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(scheduler_jobs, "launch_proteindj_workflow", _failing_launch)

    scheduler_jobs.launch_job(queued_job.id)

    test_db.refresh(queued_job)
    assert queued_job.attempts == scheduler_jobs.LAUNCH_MAX_ATTEMPTS
    assert queued_job.status == "failed"
    assert queued_job.error == "Seqera launch failed"
    assert queued_job.last_attempt_at is not None
    assert queued_job.next_attempt_at is None


def test_refresh_user_credits_dry_run_does_not_modify_db(test_db, monkeypatch):
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    user = AppUser(
        auth0_user_id="auth0|dry-run",
        name="Dry Run",
        email="dry-run@example.com",
        credit=50,
        sbp_bundle_credit_granted_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    test_db.add(user)
    test_db.commit()

    scheduler_jobs.refresh_user_credits(dry_run=True)

    test_db.refresh(user)
    assert user.credit == 50


def test_refresh_user_credits_only_resets_approved_users(test_db, monkeypatch):
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    unapproved_user = AppUser(
        auth0_user_id="auth0|unapproved",
        name="Unapproved",
        email="unapproved@example.com",
        credit=10,
    )
    already_granted_at = datetime(2026, 1, 1, tzinfo=UTC)
    approved_user = AppUser(
        auth0_user_id="auth0|approved",
        name="Approved",
        email="approved@example.com",
        credit=200,
        sbp_bundle_credit_granted_at=already_granted_at,
    )
    test_db.add_all([unapproved_user, approved_user])
    test_db.commit()

    scheduler_jobs.refresh_user_credits()

    test_db.refresh(unapproved_user)
    test_db.refresh(approved_user)
    # Never went through role approval, so the monthly refresh leaves them untouched.
    assert unapproved_user.credit == 10
    assert unapproved_user.sbp_bundle_credit_granted_at is None
    assert approved_user.credit == scheduler_jobs.SBP_USER_CREDIT_ALLOWANCE
    assert approved_user.credit_updated_by == scheduler_jobs.MONTHLY_CREDIT_REFRESH_ACTOR
    # (SQLite round-trips DateTime(timezone=True) values as naive, hence replace().)
    assert approved_user.sbp_bundle_credit_granted_at.replace(tzinfo=UTC) == already_granted_at


def test_refresh_user_credits_does_not_double_grant_across_refresh_cycles(
    test_db, monkeypatch, mocker: MockerFixture, mock_settings
):
    """Once a user is approved and refreshed, a later refresh cycle must not
    stack another SBP_USER_CREDIT_ALLOWANCE on top of their current balance."""
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    user = AppUser(auth0_user_id="auth0|race", name="Race", email="race@example.com", credit=0)
    test_db.add(user)
    test_db.commit()

    # Unapproved: a refresh before role approval is a no-op.
    scheduler_jobs.refresh_user_credits()
    test_db.refresh(user)
    assert user.credit == 0

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={
            "sub": "auth0|race",
            "https://biocommons.org.au/roles": ["biocommons/group/sbp_workflow_execution"],
        },
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    get_current_user_id(credentials, test_db, mock_settings)
    test_db.refresh(user)
    assert user.credit == scheduler_jobs.SBP_USER_CREDIT_ALLOWANCE

    # Now approved: further refresh cycles reset, not add.
    scheduler_jobs.refresh_user_credits()
    test_db.refresh(user)
    assert user.credit == scheduler_jobs.SBP_USER_CREDIT_ALLOWANCE


def test_queue_pending_result_archives_enqueues_only_eligible_runs(
    test_db, persistent_models, mocker
):
    now = datetime.now(UTC)
    owner = AppUserFactory.create_sync()
    pending = WorkflowRunFactory.create_sync(
        owner=owner,
        sync_completed_at=now,
        result_archive_status=ResultArchiveStatus.PENDING,
        result_archive_timestamp=None,
    )
    stale = WorkflowRunFactory.create_sync(
        owner=owner,
        sync_completed_at=now,
        result_archive_status=ResultArchiveStatus.BUILDING,
        result_archive_timestamp=now - result_archive.RESULT_ARCHIVE_BUILD_TIMEOUT,
    )
    WorkflowRunFactory.create_sync(
        owner=owner, sync_completed_at=None, result_archive_status=ResultArchiveStatus.PENDING
    )
    WorkflowRunFactory.create_sync(
        owner=owner, sync_completed_at=now, result_archive_status=ResultArchiveStatus.READY
    )
    WorkflowRunFactory.create_sync(
        owner=owner,
        sync_completed_at=now,
        result_archive_status=ResultArchiveStatus.BUILDING,
        result_archive_timestamp=now,
    )
    WorkflowRunFactory.create_sync(
        owner=owner,
        sync_completed_at=now,
        result_archive_status=ResultArchiveStatus.PENDING,
        result_archive_timestamp=now,
    )
    scheduler = BackgroundScheduler()
    mocker.patch.object(result_archive, "SCHEDULER", scheduler)
    build = mocker.spy(result_archive, "build_result_archive")

    result_archive.queue_pending_result_archives(dry_run=True, db_session=test_db)
    assert scheduler.get_jobs() == []
    assert stale.result_archive_status == ResultArchiveStatus.BUILDING

    result_archive.queue_pending_result_archives(db_session=test_db)
    result_archive.queue_pending_result_archives(db_session=test_db)

    assert {job.kwargs["run_id"] for job in scheduler.get_jobs()} == {pending.id, stale.id}
    assert len(scheduler.get_jobs()) == 2
    for job in scheduler.get_jobs():
        assert job.func is build
        assert job.executor == "result_archives"
    assert stale.result_archive_status == ResultArchiveStatus.PENDING
    build.assert_not_called()


def test_build_result_archive_uploads_partial_results(test_db, persistent_models, mocker):
    workflow = WorkflowFactory.create_sync(name="de-novo-design")
    run = WorkflowRunFactory.create_sync(
        owner=AppUserFactory.create_sync(),
        workflow=workflow,
        tool="bindcraft",
        seqera_final_status="SUCCEEDED",
        sync_completed_at=datetime.now(UTC),
        result_archive_status=ResultArchiveStatus.PENDING,
        result_archive_timestamp=None,
    )
    DataTransferFactory.create_sync(
        workflow_run=run, provider="globus", direction="output", status="failed"
    )
    source_key = f"{run.id}/results/ranked_designs/model.pdb"
    source = S3ObjectFactory.create_sync(object_key=source_key, uri=f"s3://test/{source_key}")
    RunOutputFactory.create_sync(run_id=run.id, s3_object_id=source.object_key)
    content = b"ATOM\n"
    mocker.patch(
        "app.services.results_utils.stream_s3_bytes",
        return_value=StreamingBody(BytesIO(content), len(content)),
    )
    s3 = mocker.patch("app.services.s3.get_s3_client").return_value

    def check_upload(file, bucket, key, *, ExtraArgs):
        assert run.result_archive_status == ResultArchiveStatus.BUILDING
        assert key.startswith(f"{run.id}/downloads/")
        assert ExtraArgs["ContentType"] == "application/zip"
        with ZipFile(file) as archive:
            assert archive.namelist() == ["pdb/model.pdb"]
            assert archive.read("pdb/model.pdb") == content

    s3.upload_fileobj.side_effect = check_upload

    result_archive.build_result_archive(run.id, db_session=test_db)
    result_archive.build_result_archive(run.id, db_session=test_db)

    assert run.results_sync_status == "partial"
    assert run.result_archive_status == ResultArchiveStatus.READY
    assert run.result_archive_s3_key == s3.upload_fileobj.call_args.args[2]
    assert run.result_archive_timestamp == run.sync_completed_at
    s3.upload_fileobj.assert_called_once()


def test_build_result_archive_retries_failed_s3_read(test_db, persistent_models, mocker):
    run = WorkflowRunFactory.create_sync(
        owner=AppUserFactory.create_sync(),
        sync_completed_at=datetime.now(UTC),
        result_archive_status=ResultArchiveStatus.PENDING,
        result_archive_timestamp=None,
    )
    upload = mocker.patch.object(
        result_archive, "upload_result_archive", side_effect=S3ServiceError("S3 read failed")
    )

    result_archive.build_result_archive(run.id, db_session=test_db)
    result_archive.build_result_archive(run.id, db_session=test_db)

    assert run.result_archive_status == ResultArchiveStatus.PENDING
    assert run.result_archive_s3_key is None
    assert run.result_archive_timestamp is not None
    upload.assert_awaited_once()


def test_build_result_archive_does_not_publish_after_resync(test_db, persistent_models, mocker):
    now = datetime.now(UTC)
    run = WorkflowRunFactory.create_sync(
        owner=AppUserFactory.create_sync(),
        sync_completed_at=now - timedelta(hours=1),
        result_archive_status=ResultArchiveStatus.PENDING,
        result_archive_timestamp=None,
    )

    async def resync_during_upload(db, run, *, settings):
        run.mark_results_synced(db, now)
        db.commit()
        return f"{run.id}/downloads/stale.zip"

    mocker.patch.object(result_archive, "upload_result_archive", side_effect=resync_during_upload)

    result_archive.build_result_archive(run.id, db_session=test_db)

    assert run.result_archive_status == ResultArchiveStatus.PENDING
    assert run.result_archive_s3_key is None
    assert run.result_archive_timestamp is None


def test_sync_data_transfers_dry_run_does_not_call_globus_transfer(
    test_db, persistent_models, monkeypatch, mocker: MockerFixture
):
    """dry_run only counts eligible rows - it must never touch Globus or the DB."""
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    workflow_run = WorkflowRunFactory.create_sync()
    DataTransferFactory.create_sync(workflow_run=workflow_run, provider="globus", status="pending")
    DataTransferFactory.create_sync(
        workflow_run=workflow_run, provider="globus", status="completed"
    )
    DataTransferFactory.create_sync(workflow_run=workflow_run, provider="s3", status="pending")
    mock_sync = mocker.patch.object(scheduler_jobs.globus_transfer, "sync_data_transfers")

    scheduler_jobs.sync_data_transfers(dry_run=True)

    mock_sync.assert_not_called()


def test_sync_data_transfers_calls_globus_transfer_sync(
    test_db, monkeypatch, mocker: MockerFixture
):
    monkeypatch.setattr(scheduler_jobs, "get_db", _get_db_override(test_db))
    mock_result = SimpleNamespace(
        checked=2,
        submitted=1,
        completed=1,
        failed=0,
        errored=0,
    )
    mock_sync = mocker.patch.object(
        scheduler_jobs.globus_transfer, "sync_data_transfers", return_value=mock_result
    )

    scheduler_jobs.sync_data_transfers(dry_run=False)

    mock_sync.assert_called_once_with(test_db, limit=scheduler_jobs.DATA_TRANSFER_SYNC_BATCH_LIMIT)


@pytest.mark.parametrize(
    "dependency, expected",
    [
        ("native", "pending"),
        ("pending_input", "staging"),
        ("in_progress_input", "staging"),
        ("completed_input", "pending"),
        ("failed_input", "failed"),
        ("pending_repo", "staging"),
        ("in_progress_repo", "staging"),
        ("completed_repo", "pending"),
        ("failed_repo", "failed"),
    ],
)
def test_promote_staging_jobs_checks_dependencies(
    test_db,
    persistent_models,
    default_backend,
    dependency,
    expected,
):
    from tests.datagen import WorkflowRepoStatusFactory

    workflow = WorkflowFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        workflow=workflow, backend=default_backend, owner=AppUserFactory.create_sync()
    )
    repo_dependency = dependency.endswith("_repo")
    job = QueuedJobFactory.create_sync(
        workflow=workflow,
        workflow_run=run,
        status="staging",
        next_attempt_at=None,
        repository_transfer="globus" if repo_dependency else "native",
        repository_location="/backend/checkout" if repo_dependency else None,
        repository_ready=not repo_dependency,
    )
    if dependency.endswith("_input"):
        DataTransferFactory.create_sync(
            workflow_run=run,
            direction="input",
            provider="globus",
            status=dependency.removesuffix("_input"),
            error_message="input failed",
        )
    elif repo_dependency:
        WorkflowRepoStatusFactory.create_sync(
            workflow=workflow,
            compute_backend=default_backend,
            location=job.repository_location,
            status=dependency.removesuffix("_repo"),
            error_message="repository failed",
        )
    scheduler_jobs.promote_staging_jobs(db_session=test_db)
    test_db.refresh(job)
    assert job.status == expected
    if expected == "pending":
        assert job.next_attempt_at is not None
    elif expected == "failed":
        assert "failed" in job.error


@pytest.mark.parametrize("status", ["pending", "launching", "submitted", "failed", "cancelled"])
def test_promote_staging_jobs_ignores_other_statuses(test_db, persistent_models, mocker, status):
    job = _create_queued_job(status=status)
    promote = mocker.patch("app.scheduler.jobs.promote_ready_job")
    scheduler_jobs.promote_staging_jobs(db_session=test_db)
    promote.assert_not_called()
    test_db.refresh(job)
    assert job.status == status


def test_promote_staging_jobs_dry_run_does_not_modify_jobs(test_db, persistent_models, mocker):
    job = _create_queued_job(status="staging")
    promote = mocker.patch("app.scheduler.jobs.promote_ready_job")
    commit = mocker.spy(test_db, "commit")
    scheduler_jobs.promote_staging_jobs(dry_run=True, db_session=test_db)
    promote.assert_not_called()
    commit.assert_not_called()
    test_db.refresh(job)
    assert job.status == "staging"


def test_promote_staging_jobs_continues_after_error(test_db, persistent_models, mocker):
    broken = _create_queued_job(status="staging")
    healthy = _create_queued_job(status="staging", workflow_name="single-prediction")
    broken.queued_at = datetime.now(UTC) - timedelta(minutes=1)
    healthy.queued_at = datetime.now(UTC)
    test_db.commit()
    broken_id = broken.id
    promote = scheduler_jobs.promote_ready_job

    def fail_one_job(session, job):
        if job.id == broken_id:
            raise RuntimeError("cannot check this job")
        promote(session, job)

    mocker.patch("app.scheduler.jobs.promote_ready_job", side_effect=fail_one_job)
    scheduler_jobs.promote_staging_jobs(db_session=test_db)
    test_db.refresh(broken)
    test_db.refresh(healthy)
    assert broken.status == "staging"
    assert healthy.status == "pending"
