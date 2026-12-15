import asyncio
import os
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import Protocol, cast
from uuid import UUID

from loguru import logger
from sqlalchemy import CursorResult, func, or_, select, update
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db.models import ComputeBackend, WorkflowRepoStatus
from ..db.models.core import AppUser, DataTransfer, WorkflowRun
from ..db.models.job_queue import QueuedJob
from ..db.models.system_status import SystemStatusIncident
from ..routes.dependencies import get_db
from ..schemas.backend import ComputeBackendName
from ..schemas.workflows.shared import TERMINAL_SEQERA_STATUSES, WorkflowName
from ..services import gadi_pbs_jobs, globus_transfer, health, seqera, workflow_repo_staging
from ..services.credits import MONTHLY_CREDIT_REFRESH_ACTOR, SBP_USER_CREDIT_ALLOWANCE
from ..services.job_queue import promote_ready_job
from ..services.job_sync import get_runs_requiring_sync, sync_workflow_runs
from ..services.proteindj_executor import launch_proteindj_workflow
from ..services.proteinfold_executor import launch_proteinfold_workflow
from ..services.seqera import WorkflowLaunchResult
from ..services.wisps_executor import launch_wisps_workflow
from . import SCHEDULER

LAUNCH_MAX_ATTEMPTS = 5
RETRY_DELAY_BASE = 5 * 60
# Keeps retries from colliding with other 5-min-cadence scheduler jobs.
RETRY_DELAY_JITTER_SECONDS = 120
LAUNCH_JOB_OFFSET_SECONDS = 30
LAUNCH_MISFIRE_GRACE_SECONDS = 30 * 60

DATA_TRANSFER_SYNC_BATCH_LIMIT = int(os.getenv("DATA_TRANSFER_SYNC_BATCH_LIMIT", "100"))

# The Gadi PBS snapshot refreshes every 5 minutes (see run_scheduler.py's
# GADI_PBS_JOBS_SYNC_INTERVAL)
STALE_PBS_SNAPSHOT_TIMEOUT = timedelta(minutes=30)


def with_scheduler_db_session[SchedulerJob: Callable[..., object]](
    func: SchedulerJob,
) -> SchedulerJob:
    """
    Decorator to run jobs with a database session. Automatically
    closes the DB session.
    """

    @wraps(func)
    def wrapper(*args: object, **kwargs: object) -> object:
        provided_db_session = kwargs.pop("db_session", None)
        if provided_db_session is not None:
            return func(*args, db_session=provided_db_session, **kwargs)

        db_context = get_db()
        db_session = next(db_context)
        try:
            return func(*args, db_session=db_session, **kwargs)
        finally:
            db_context.close()

    return cast(SchedulerJob, wrapper)


def require_scheduler_db_session(db_session: Session | None) -> Session:
    if db_session is None:
        raise RuntimeError("Scheduler job called without a database session")
    return db_session


class LaunchFunction(Protocol):
    """
    Type annotation for workflow launch functions
    """

    def __call__(
        self,
        *,
        queued_job: QueuedJob,
        settings: Settings,
        dry_run: bool = False,
    ) -> Awaitable[WorkflowLaunchResult | None]: ...


class WorkflowCapacityCheck(Protocol):
    """Return available workflow slots, or None for an uncapped backend."""

    def __call__(
        self, db_session: Session, backend: ComputeBackend, settings: Settings | None = None
    ) -> int | None: ...


def get_retry_delay(job: QueuedJob) -> timedelta:
    """Exponential backoff plus jitter (see RETRY_DELAY_JITTER_SECONDS)."""
    base_delay = RETRY_DELAY_BASE * (2**job.attempts - 1)
    jitter = random.uniform(0, RETRY_DELAY_JITTER_SECONDS)
    return timedelta(seconds=base_delay + jitter)


def _as_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_seqera_api_available(db_session: Session, settings: Settings | None = None) -> bool:
    """Check shared API health independently of compute environment health.

    Normally reads the shared cache only - never runs a live probe itself.
    Keeping the cache fresh is the dedicated refresh_seqera_health_status
    scheduler job's responsibility, so a slow/hung Seqera probe can no longer
    stall every submit_pending_jobs/launch_job tick the way an inline check
    would. The only exception is a cold cache (e.g. right after a fresh
    deploy, before that job's first run): assuming healthy there would let
    submission proceed with zero actual signal on Seqera's state, so this
    falls back to a one-off live probe (which also populates the cache for
    the next call) rather than guessing.
    """
    settings = settings or get_settings()
    if settings.seqera.skip_health_gate:
        logger.warning(
            "Skipping Seqera health gate (SEQERA_SKIP_HEALTH_GATE=true) - "
            "local testing only, do not enable in a real environment."
        )
        return True
    cached_status = health.get_cached_system_status(db_session, scope="seqera_api")
    if cached_status is not None:
        logger.info(f"Seqera API status is {cached_status.overall_status} (cached).")
        return cached_status.overall_status == "healthy"

    logger.info("No cached Seqera health status yet; running a live probe.")
    system_status = asyncio.run(
        health.get_system_status(db_session, settings=settings, scope="seqera_api")
    )
    logger.info(f"Seqera API status is {system_status.overall_status}.")
    return system_status.overall_status == "healthy"


def is_backend_available(
    db_session: Session, backend: ComputeBackend, settings: Settings | None = None
) -> bool:
    """Check the assigned backend's compute environment and optional agent health."""
    if not backend.enabled:
        return False
    settings = settings or get_settings()
    if settings.seqera.skip_health_gate:
        logger.warning("Skipping health gate for backend {} (local testing only).", backend.name)
        return True
    try:
        backend_status = health.get_cached_system_status(db_session, scope=backend)
        if backend_status is None:
            logger.info("No cached health for backend {}; running a live probe.", backend.name)
            backend_status = asyncio.run(
                health.get_system_status(db_session, scope=backend, settings=settings)
            )
    except Exception:
        db_session.rollback()
        logger.exception("Could not determine health for backend {}.", backend.name)
        return False
    logger.info("Backend {} status is {}.", backend.name, backend_status.overall_status)
    return backend_status.overall_status == "healthy"


@with_scheduler_db_session
def refresh_gadi_pbs_jobs(
    dry_run: bool = False,
    *,
    settings: Settings | None = None,
    db_session: Session | None = None,
) -> None:
    """Push the latest Gadi-side sbp_service jobs snapshot into S3 via Globus.

    See services/globus_transfer.sync_gadi_pbs_jobs - fire-and-forget,
    no DB row, since the source file is regenerated every cycle regardless.
    """
    if dry_run:
        logger.info("Dry run - not submitting Gadi PBS jobs transfer")
        return
    db_session = require_scheduler_db_session(db_session)
    backend = ComputeBackend.get_by_name(db_session, ComputeBackendName.GADI)
    if backend is None or not backend.enabled:
        logger.info("Skipping PBS snapshot refresh: Gadi is absent or disabled.")
        return
    settings = settings or get_settings()
    globus_transfer.sync_gadi_pbs_jobs(
        globus_settings=backend.get_globus_settings(), settings=settings
    )
    logger.info("Submitted Gadi PBS jobs transfer to Globus.")


@with_scheduler_db_session
def refresh_seqera_health_status(
    dry_run: bool = False, *, db_session: Session | None = None
) -> None:
    """Refresh shared API health and each enabled backend on their own cache keys.

    Submission gates normally read these caches, with live probes only on a cold cache.
    """
    db_session = require_scheduler_db_session(db_session)
    if dry_run:
        logger.info("Dry run - not probing Seqera or refreshing the health cache")
        return
    # Close incidents for any backends that have been disabled
    SystemStatusIncident.close_for_disabled_backends(db_session, ended_at=datetime.now(UTC))
    # Persist monitoring cessation even if the following API probe fails.
    db_session.commit()
    settings = get_settings()
    status = asyncio.run(
        health.get_system_status(
            db_session, settings=settings, scope="seqera_api", force_refresh=True
        )
    )
    logger.info(f"Refreshed Seqera health status: {status.overall_status}.")
    backends = db_session.scalars(select(ComputeBackend).where(ComputeBackend.enabled)).all()
    for backend in backends:
        try:
            asyncio.run(
                health.get_system_status(
                    db_session, settings=settings, scope=backend, force_refresh=True
                )
            )
        except Exception:
            db_session.rollback()
            logger.exception("Failed to refresh health for backend {}.", backend.name)


@with_scheduler_db_session
def launch_job(job_id: UUID, dry_run: bool = False, *, db_session: Session | None = None) -> None:
    db_session = require_scheduler_db_session(db_session)
    logger.info(f"Launching job {job_id}...")
    settings = get_settings()

    job = db_session.get(QueuedJob, job_id)
    if job is None:
        return

    now = datetime.now(tz=UTC)
    if job.status != "launching":
        logger.info(f"Skipping job {job_id}: queue status is {job.status!r}, not 'launching'.")
        return
    if job.next_attempt_at is None:
        logger.warning(f"Job {job_id} was marked launching without next_attempt_at; releasing it.")
        if not dry_run:
            job.release_launch_reservation(db_session, next_attempt_at=now, commit=True)
        return
    if _as_aware_utc(job.next_attempt_at) > now:
        logger.info(f"Skipping job {job_id}: launch reservation is not due yet.")
        return

    backend = job.workflow_run.backend
    if backend is None:
        logger.warning(f"Skipping job {job_id}: backend not recorded.")
        return
    ok_to_launch = is_seqera_api_available(db_session, settings=settings) and is_backend_available(
        db_session, backend, settings=settings
    )
    if not ok_to_launch:
        logger.warning("Skipping job launching while system status is unhealthy.")
        if not dry_run:
            job.next_attempt_at = now
            db_session.add(job)
            db_session.commit()
        return

    launch_func: LaunchFunction
    workflow_name: WorkflowName = cast(WorkflowName, job.workflow.name)
    if workflow_name in ("interaction-screening", "bulk-prediction"):
        launch_func = launch_wisps_workflow
    elif workflow_name in ("single-prediction", "proteinfold"):
        launch_func = launch_proteinfold_workflow
    elif workflow_name in ("de-novo-design", "bindflow", "bindcraft"):
        # de-novo-design covers two algorithms (bindcraft vs rfdiffusion), both
        # via the proteindj executor - it derives design_mode from workflow_run.tool.
        launch_func = launch_proteindj_workflow
    else:
        raise ValueError(f"Unsupported workflow: {job.workflow.name}")
    try:
        result = asyncio.run(launch_func(queued_job=job, settings=settings, dry_run=dry_run))
        if dry_run:
            logger.info("Dry run - not updating job status")
        else:
            if result is not None:
                job.workflow_run.seqera_run_id = result.workflow_id
            job.attempts += 1
            job.status = "submitted"
            job.submitted_at = now
            job.next_attempt_at = None
            job.last_attempt_at = now
            job.error = None
            db_session.add(job)
            db_session.commit()
        return
    except Exception as e:
        logger.error(f"Error launching workflow: {e}")
        if not dry_run:
            job.attempts += 1
            job.error = str(e)
            job.last_attempt_at = now
            if job.attempts >= LAUNCH_MAX_ATTEMPTS:
                job.status = "failed"
                job.next_attempt_at = None
            else:
                job.status = "pending"
                delay = get_retry_delay(job)
                job.next_attempt_at = now + delay
            db_session.add(job)
            db_session.commit()
        return


def get_gadi_workflow_capacity(
    db_session: Session, backend: ComputeBackend, settings: Settings | None = None
) -> int | None:
    """
    How many more workflows can be submitted to Gadi right now, per sbp_service's
    queued + running jobs in the workflow/workflow-exec queues (see
    backend.max_workflows). Both queues count, since Gadi's own job limit
    isn't documented to only consider the exec queue.

    Also counts jobs submitted after the snapshot (it lags reality), so
    consecutive ticks don't each fill the cap from the same stale count.

    If the snapshot is stuck, falls back to Seqera's own live active-workflow
    count instead of a rolling time window - a window would still fail open
    the longer the snapshot stays stuck, since long-running jobs age out of it.
    """
    max_jobs = backend.max_workflows
    if max_jobs is None:
        return None
    settings = settings or get_settings()
    snapshot = asyncio.run(gadi_pbs_jobs.get_pbs_jobs(settings=settings))
    snapshot_age = datetime.now(UTC) - snapshot.generated_at

    if snapshot_age > STALE_PBS_SNAPSHOT_TIMEOUT:
        logger.warning(
            f"Gadi PBS snapshot is stale ({snapshot_age} old, generated at "
            f"{snapshot.generated_at.isoformat()}) - falling back to Seqera's own "
            "active-workflow count instead of the unusable PBS job count."
        )
        active_count = asyncio.run(
            seqera.count_active_workflows(
                workspace_id=backend.seqera_workspace_id, settings=settings
            )
        )
        capacity = max(0, max_jobs - active_count)
        logger.info(
            f"{active_count}/{max_jobs} jobs active per Seqera (PBS snapshot unusable); "
            f"{capacity} submission slot(s) available."
        )
        return capacity

    pbs_count = sum(
        gadi_pbs_jobs.count_active_jobs_in_queue(snapshot, queue)
        for queue in (gadi_pbs_jobs.WORKFLOW_QUEUE, gadi_pbs_jobs.WORKFLOW_EXEC_QUEUE)
    )
    submitted_since_snapshot = (
        db_session.scalar(
            select(func.count())
            .select_from(QueuedJob)
            .join(WorkflowRun, QueuedJob.workflow_run_id == WorkflowRun.id)
            .where(
                WorkflowRun.backend_id == backend.id,
                QueuedJob.status == "submitted",
                QueuedJob.submitted_at > snapshot.generated_at,
            )
        )
        or 0
    )
    active_count = pbs_count + submitted_since_snapshot
    capacity = max(0, max_jobs - active_count)
    logger.info(
        f"{active_count}/{max_jobs} jobs active in Gadi workflow/"
        f"{gadi_pbs_jobs.WORKFLOW_EXEC_QUEUE} queues ({pbs_count} in PBS snapshot from "
        f"{snapshot.generated_at.isoformat()}, {submitted_since_snapshot} submitted since; "
        f"{capacity} submission slot(s) available)."
    )
    return capacity


def get_submitted_workflow_capacity(
    db_session: Session, backend: ComputeBackend, settings: Settings | None = None
) -> int | None:
    """Placeholder capacity based on submitted runs without a terminal Seqera status."""
    if backend.max_workflows is None:
        return None
    active_count = (
        db_session.scalar(
            select(func.count())
            .select_from(WorkflowRun)
            .where(
                WorkflowRun.backend_id == backend.id,
                WorkflowRun.queued_jobs.any(QueuedJob.status == "submitted"),
                or_(
                    WorkflowRun.seqera_final_status.is_(None),
                    func.upper(WorkflowRun.seqera_final_status).not_in(TERMINAL_SEQERA_STATUSES),
                ),
            )
        )
        or 0
    )
    return max(0, backend.max_workflows - active_count)


WORKFLOW_CAPACITY_CHECKS: dict[ComputeBackendName, WorkflowCapacityCheck] = {
    ComputeBackendName.GADI: get_gadi_workflow_capacity,
    ComputeBackendName.SETONIX: get_submitted_workflow_capacity,
}


def get_available_workflow_capacity(
    db_session: Session, backend: ComputeBackend, settings: Settings | None = None
) -> int | None:
    """Return backend capacity, or None when no workflow cap is configured."""
    return WORKFLOW_CAPACITY_CHECKS[backend.name](db_session, backend, settings)


@with_scheduler_db_session
def promote_staging_jobs(dry_run: bool = False, *, db_session: Session | None = None) -> None:
    """Recheck staging dependencies and promote ready jobs before the submission tick."""
    db_session = require_scheduler_db_session(db_session)
    if dry_run:
        count = db_session.scalar(
            select(func.count()).select_from(QueuedJob).where(QueuedJob.status == "staging")
        )
        logger.info(f"Dry run - found {count} staging job(s) to check.")
        return
    job_ids = db_session.scalars(
        select(QueuedJob.id)
        .where(QueuedJob.status == "staging")
        .order_by(QueuedJob.queued_at.asc(), QueuedJob.id.asc())
    ).all()
    promoted = 0
    failed = 0
    errored = 0
    for job_id in job_ids:
        try:
            job = db_session.get(QueuedJob, job_id, populate_existing=True)
            if job is None or job.status != "staging":
                continue
            promote_ready_job(db_session, job)
            promoted += job.status == "pending"
            failed += job.status == "failed"
        except Exception:
            db_session.rollback()
            logger.exception(f"Failed to check staging readiness for job {job_id}")
            errored += 1
    logger.info(
        f"Checked {len(job_ids)} staging job(s): promoted={promoted}, failed={failed}, errored={errored}."
    )


@with_scheduler_db_session
def submit_pending_jobs(dry_run: bool = False, *, db_session: Session | None = None):
    db_session = require_scheduler_db_session(db_session)
    logger.info("Checking for pending jobs...")
    settings = get_settings()
    ok_to_launch = is_seqera_api_available(db_session, settings=settings)
    if not ok_to_launch:
        logger.warning("Skipping pending job submission while system status is unhealthy.")
        return

    now = datetime.now(tz=UTC)
    pending_query = (
        select(QueuedJob)
        .where(
            QueuedJob.status.in_(["pending", "launching"]),
            QueuedJob.next_attempt_at <= now,
        )
        .order_by(QueuedJob.queued_at.asc(), QueuedJob.id.asc())
    )

    pending_jobs = db_session.scalars(pending_query).all()
    logger.info(f"Found {len(pending_jobs)} pending jobs.")
    capacities: dict[UUID, int | None] = {}
    available_backends: dict[UUID, bool] = {}
    jobs_to_submit = []
    for job in pending_jobs:
        backend = job.workflow_run.backend
        if backend is None:
            logger.warning(f"Skipping queued job {job.id}: no compute backend is assigned.")
            continue
        if backend.id not in available_backends:
            available_backends[backend.id] = is_backend_available(
                db_session, backend, settings=settings
            )
        if not available_backends[backend.id]:
            continue
        if backend.id not in capacities:
            try:
                capacities[backend.id] = get_available_workflow_capacity(
                    db_session, backend=backend, settings=settings
                )
            except gadi_pbs_jobs.GadiPbsJobsError as exc:
                logger.warning(f"Could not determine workflow capacity for {backend.name}: {exc}")
                capacities[backend.id] = 0
        capacity = capacities[backend.id]
        if capacity is not None:
            if capacity <= 0:
                continue
            capacities[backend.id] = capacity - 1
        jobs_to_submit.append(job)
    if len(jobs_to_submit) < len(pending_jobs):
        logger.info(
            f"Only submitting {len(jobs_to_submit)} of {len(pending_jobs)} pending jobs "
            "due to backend health, capacity, or missing backend assignments."
        )
    for index, job in enumerate(jobs_to_submit):
        launch_id = f"launch_job_{job.id}"
        next_run_time = now + timedelta(seconds=index * LAUNCH_JOB_OFFSET_SECONDS)
        # Ignore if already scheduled
        scheduled_job = SCHEDULER.get_job(launch_id, jobstore="memory")
        if scheduled_job is not None:
            scheduled_run_time = getattr(scheduled_job, "next_run_time", None)
            if scheduled_run_time is None:
                scheduled_run_time = next_run_time
            if not dry_run:
                job.reserve_for_launch(
                    db_session,
                    next_attempt_at=_as_aware_utc(scheduled_run_time),
                    commit=True,
                )
            continue

        if not dry_run:
            job.reserve_for_launch(db_session, next_attempt_at=next_run_time, commit=True)

        try:
            SCHEDULER.add_job(
                launch_job,
                id=launch_id,
                jobstore="memory",
                kwargs={"job_id": job.id, "dry_run": dry_run},
                name=launch_id,
                max_instances=1,
                replace_existing=True,
                next_run_time=next_run_time,
                # Allow a long grace time for job launches, don't want them missed
                misfire_grace_time=LAUNCH_MISFIRE_GRACE_SECONDS,
            )
        except Exception:
            if not dry_run:
                job.release_launch_reservation(db_session, next_attempt_at=now, commit=True)
            raise

    logger.info("Finished submitting pending jobs.")


@with_scheduler_db_session
def refresh_user_credits(dry_run: bool = False, *, db_session: Session | None = None):
    """Reset every SBP-approved user's credit to the standard monthly allowance.

    Scoped to users who have already been through the one-time bundle grant
    (``sbp_bundle_credit_granted_at IS NOT NULL``) so accounts that merely
    logged in without ever having their workflow-execution role approved
    don't get free credit, and so a role approval landing between refreshes
    can never race the grant's own IS NULL guard (app/routes/dependencies.py).
    """
    db_session = require_scheduler_db_session(db_session)
    approved_filter = AppUser.sbp_bundle_credit_granted_at.is_not(None)
    if dry_run:
        user_count = db_session.scalar(
            select(func.count()).select_from(AppUser).where(approved_filter)
        )
        logger.info(
            f"Dry run - would refresh credit to {SBP_USER_CREDIT_ALLOWANCE} for "
            f"{user_count} approved user(s)."
        )
        return

    result = cast(
        CursorResult,
        db_session.execute(
            update(AppUser)
            .where(approved_filter)
            .values(
                credit=SBP_USER_CREDIT_ALLOWANCE,
                credit_updated_at=datetime.now(UTC),
                credit_updated_by=MONTHLY_CREDIT_REFRESH_ACTOR,
            )
        ),
    )
    db_session.commit()
    logger.info(
        f"Refreshed credit to {SBP_USER_CREDIT_ALLOWANCE} for {result.rowcount} approved "
        "user(s)."
    )


@with_scheduler_db_session
def sync_completed_workflow_runs(dry_run: bool = False, *, db_session: Session | None = None):
    db_session = require_scheduler_db_session(db_session)
    logger.info("Checking for completed workflow runs to sync...")
    settings = get_settings()
    if dry_run:
        runs = get_runs_requiring_sync(db_session, limit=settings.seqera.workflow_sync_batch_limit)
        logger.info(f"Dry run - found {len(runs)} workflow run(s) requiring sync.")
        return

    ok_to_sync = is_seqera_api_available(db_session, settings=settings)
    if not ok_to_sync:
        logger.warning("Skipping workflow run result sync while system status is unhealthy.")
        return

    result = asyncio.run(
        sync_workflow_runs(
            db_session,
            limit=settings.seqera.workflow_sync_batch_limit,
            settings=settings,
        )
    )
    logger.info(
        "Finished syncing workflow runs: "
        f"checked={result.checked}, completed={result.completed}, "
        f"skipped={result.skipped}, errored={result.errored}."
    )
    for run_result in result.results:
        if run_result.error is None:
            continue
        logger.warning(
            "Workflow run sync failed: "
            f"run_id={run_result.run_id}, "
            f"seqera_run_id={run_result.seqera_run_id}, "
            f"error={run_result.error}"
        )


@with_scheduler_db_session
def sync_data_transfers(dry_run: bool = False, *, db_session: Session | None = None):
    """Submit pending and poll in-progress Globus data transfers, notifying the
    workflow launcher (flips QueuedJob "staging" -> "pending"/"failed") once a
    run's input staging settles. Finalizing completed workflow runs once output
    transfers settle is owned solely by sync_completed_workflow_runs. Also
    submits/polls the Globus delete tasks that clean up a completed output
    transfer's Gadi source once S3 has it (see sync_data_cleanups)."""
    db_session = require_scheduler_db_session(db_session)
    logger.info("Checking for Globus data transfers to sync...")
    if dry_run:
        pending_count = db_session.scalar(
            select(func.count())
            .select_from(DataTransfer)
            .where(
                DataTransfer.provider == "globus",
                DataTransfer.status.in_(["pending", "in_progress"]),
            )
        )
        pending_cleanup_count = db_session.scalar(
            select(func.count())
            .select_from(DataTransfer)
            .where(
                DataTransfer.provider == "globus",
                DataTransfer.cleanup_status.in_(["pending", "in_progress"]),
            )
        )
        logger.info(
            f"Dry run - found {pending_count} Globus data transfer(s) and "
            f"{pending_cleanup_count} Globus cleanup(s) requiring sync."
        )
        return

    result = globus_transfer.sync_data_transfers(db_session, limit=DATA_TRANSFER_SYNC_BATCH_LIMIT)
    logger.info(
        "Finished syncing Globus data transfers: "
        f"checked={result.checked}, submitted={result.submitted}, "
        f"completed={result.completed}, failed={result.failed}, errored={result.errored}."
    )

    cleanup_result = globus_transfer.sync_data_cleanups(
        db_session, limit=DATA_TRANSFER_SYNC_BATCH_LIMIT
    )
    logger.info(
        "Finished syncing Globus data cleanups: "
        f"checked={cleanup_result.checked}, submitted={cleanup_result.submitted}, "
        f"completed={cleanup_result.completed}, failed={cleanup_result.failed}, "
        f"errored={cleanup_result.errored}."
    )


def sync_workflow_repo_staging(dry_run: bool = False):
    """Submit pending and poll in-progress workflow repo stagings (GitHub repo
    checkouts cached on Gadi via S3 + Globus, see workflow_repo_staging.py),
    promoting any run still "staging" on a workflow whose repo just finished."""
    logger.info("Checking for workflow repo stagings to sync...")
    db_session = next(get_db())
    if dry_run:
        pending_count = db_session.scalar(
            select(func.count())
            .select_from(WorkflowRepoStatus)
            .where(WorkflowRepoStatus.status.in_(["pending", "in_progress"]))
        )
        logger.info(f"Dry run - found {pending_count} workflow repo staging(s) requiring sync.")
        return

    result = workflow_repo_staging.sync_workflow_repo_staging(db_session)
    logger.info(
        "Finished syncing workflow repo stagings: "
        f"checked={result.checked}, submitted={result.submitted}, "
        f"completed={result.completed}, failed={result.failed}, errored={result.errored}."
    )
