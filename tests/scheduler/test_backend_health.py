from datetime import UTC, datetime, timedelta

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

from app.db.models.system_status import SystemStatusCache
from app.scheduler import jobs
from app.schemas.health import HealthBackend, ProbeResult, SystemStatus
from app.services.job_sync import WorkflowRunSyncBatchResult
from tests.datagen import (
    AppUserFactory,
    ComputeBackendFactory,
    QueuedJobFactory,
    SystemStatusCacheFactory,
    SystemStatusIncidentFactory,
    WorkflowFactory,
    WorkflowRunFactory,
)


@pytest.fixture
def health_scopes(test_db, persistent_models, mocker, mock_settings):
    mock_settings.seqera.skip_health_gate = False
    mocker.patch.object(jobs, "get_settings", return_value=mock_settings)
    now = datetime.now(UTC)
    backends = [
        ComputeBackendFactory.create_sync(name=name, enabled=True, env_prefix=f"{name.upper()}_")
        for name in ("gadi", "setonix")
    ]
    for backend, state in [(None, "healthy"), (backends[0], "unhealthy"), (backends[1], "healthy")]:
        status = SystemStatus(
            overall_status=state,
            checked_at=now,
            components=[
                ProbeResult(name="seqera_compute_env" if backend else "seqera_api", status=state)
            ],
            backend=HealthBackend(id=backend.id, name=backend.name) if backend else None,
        )
        SystemStatusCacheFactory.create_sync(
            key=SystemStatusCache.key_for_backend(backend.id if backend else None),
            payload=status.model_dump(mode="json"),
            checked_at=now,
            updated_at=now,
            expires_at=now + timedelta(minutes=5),
        )
    return backends


def test_cached_api_and_backend_health_are_independent(test_db, health_scopes, mocker):
    probe = mocker.patch.object(jobs.health, "get_system_status")
    gadi, setonix = health_scopes
    assert jobs.is_seqera_api_available(test_db)
    assert not jobs.is_backend_available(test_db, gadi)
    assert jobs.is_backend_available(test_db, setonix)
    probe.assert_not_called()


@pytest.mark.parametrize("state", ["healthy", "degraded", "unhealthy"])
def test_backend_cold_cache_uses_assigned_scope(
    test_db, persistent_models, mock_settings, mocker, state
):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=True)
    status = SystemStatus(
        overall_status=state,
        checked_at=datetime.now(UTC),
        components=[],
        backend=HealthBackend(id=backend.id, name=backend.name),
    )
    probe = mocker.patch.object(jobs.health, "get_system_status", return_value=status)
    assert jobs.is_backend_available(test_db, backend, settings=mock_settings) == (
        state == "healthy"
    )
    probe.assert_awaited_once_with(test_db, scope=backend, settings=mock_settings)


def test_disabled_backend_is_unavailable_even_when_health_gate_skipped(
    test_db, health_scopes, mock_settings, mocker
):
    backend = health_scopes[1]
    backend.enabled = False
    mock_settings.seqera.skip_health_gate = True
    probe = mocker.patch.object(jobs.health, "get_system_status")
    assert not jobs.is_backend_available(test_db, backend, settings=mock_settings)
    probe.assert_not_called()


def test_backend_probe_error_defers_submission(test_db, persistent_models, mock_settings, mocker):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=True)
    mocker.patch.object(jobs.health, "get_system_status", side_effect=RuntimeError("probe failed"))
    assert not jobs.is_backend_available(test_db, backend, settings=mock_settings)


def test_backend_skip_health_gate_bypasses_probe(test_db, persistent_models, mock_settings, mocker):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=True)
    mock_settings.seqera.skip_health_gate = True
    probe = mocker.patch.object(jobs.health, "get_system_status")
    assert jobs.is_backend_available(test_db, backend, settings=mock_settings)
    probe.assert_not_called()


def test_submission_checks_each_backend_once_and_skips_unhealthy_backend(
    test_db, health_scopes, mocker
):
    scheduler = BlockingScheduler()
    mocker.patch.object(jobs, "SCHEDULER", scheduler)
    capacity = mocker.patch.object(jobs, "get_available_workflow_capacity", return_value=None)
    check = mocker.spy(jobs, "is_backend_available")
    due = datetime.now(UTC) - timedelta(minutes=1)
    created = []
    workflow = WorkflowFactory.create_sync(name="de-novo-design")
    for backend in health_scopes:
        for _ in range(2):
            run = WorkflowRunFactory.create_sync(
                workflow=workflow, backend=backend, owner=AppUserFactory.create_sync()
            )
            created.append(
                QueuedJobFactory.create_sync(
                    workflow=workflow, workflow_run=run, status="pending", next_attempt_at=due
                )
            )
    jobs.submit_pending_jobs(db_session=test_db)
    assert check.call_count == 2
    capacity.assert_called_once_with(
        test_db, backend=health_scopes[1], settings=jobs.get_settings()
    )
    assert {job.kwargs["job_id"] for job in scheduler.get_jobs()} == {
        job.id for job in created if job.workflow_run.backend == health_scopes[1]
    }
    for job in created:
        test_db.refresh(job)
        assert job.status == (
            "pending" if job.workflow_run.backend == health_scopes[0] else "launching"
        )


def test_launch_rechecks_assigned_backend_without_consuming_attempt(test_db, health_scopes, mocker):
    workflow = WorkflowFactory.create_sync(name="de-novo-design")
    run = WorkflowRunFactory.create_sync(
        workflow=workflow, backend=health_scopes[0], owner=AppUserFactory.create_sync()
    )
    job = QueuedJobFactory.create_sync(
        workflow=workflow,
        workflow_run=run,
        status="launching",
        attempts=0,
        last_attempt_at=None,
        next_attempt_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    launch = mocker.patch.object(jobs, "launch_proteindj_workflow")
    check = mocker.spy(jobs, "is_backend_available")
    jobs.launch_job(job.id, db_session=test_db)
    check.assert_called_once_with(test_db, health_scopes[0], settings=jobs.get_settings())
    launch.assert_not_called()
    test_db.refresh(job)
    assert job.status == "launching"
    assert job.attempts == 0
    assert job.last_attempt_at is None


def test_sync_uses_api_health_without_backend_gate(test_db, health_scopes, mocker):
    check = mocker.patch.object(jobs, "is_backend_available")
    sync = mocker.patch.object(
        jobs, "sync_workflow_runs", return_value=WorkflowRunSyncBatchResult(checked=0, results=[])
    )
    jobs.sync_completed_workflow_runs(db_session=test_db)
    sync.assert_awaited_once()
    check.assert_not_called()


def test_refresh_keeps_other_backends_running_after_probe_error(test_db, health_scopes, mocker):
    async def refresh(_db, *, scope="system", **kwargs):
        if scope == health_scopes[0]:
            raise RuntimeError("probe failed")
        return SystemStatus(overall_status="healthy", checked_at=datetime.now(UTC), components=[])

    probe = mocker.patch.object(jobs.health, "get_system_status", side_effect=refresh)
    jobs.refresh_seqera_health_status(db_session=test_db)
    assert probe.await_count == 3
    assert probe.await_args_list[0].kwargs["scope"] == "seqera_api"
    assert {call.kwargs["scope"].id for call in probe.await_args_list[1:]} == {
        backend.id for backend in health_scopes
    }


@pytest.mark.parametrize("api_error", [False, True])
def test_refresh_closes_disabled_backend_incidents_even_when_api_probe_fails(
    test_db, persistent_models, mocker, api_error
):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=True)
    incident = SystemStatusIncidentFactory.create_sync(
        backend=backend,
        status="unhealthy",
        started_at=datetime.now(UTC) - timedelta(hours=1),
        ended_at=None,
    )
    backend.enabled = False
    test_db.commit()
    before = datetime.now(UTC)
    probe = mocker.patch.object(
        jobs.health,
        "get_system_status",
        return_value=SystemStatus(overall_status="healthy", checked_at=before, components=[]),
        side_effect=RuntimeError("API probe failed") if api_error else None,
    )
    if api_error:
        with pytest.raises(RuntimeError, match="API probe failed"):
            jobs.refresh_seqera_health_status(db_session=test_db)
        test_db.rollback()
    else:
        jobs.refresh_seqera_health_status(db_session=test_db)
    test_db.refresh(incident)
    assert before <= incident.ended_at.replace(tzinfo=UTC) <= datetime.now(UTC)
    assert incident.status == "unhealthy"
    probe.assert_awaited_once()
    assert probe.await_args.kwargs["scope"] == "seqera_api"


def test_dry_run_does_not_close_disabled_backend_incidents(test_db, persistent_models, mocker):
    backend = ComputeBackendFactory.create_sync(name="setonix", enabled=False)
    incident = SystemStatusIncidentFactory.create_sync(backend=backend, ended_at=None)
    probe = mocker.patch.object(jobs.health, "get_system_status")
    jobs.refresh_seqera_health_status(db_session=test_db, dry_run=True)
    test_db.refresh(incident)
    assert incident.ended_at is None
    probe.assert_not_called()
