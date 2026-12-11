import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from loguru import logger
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db.models import WorkflowRun
from ..schemas.workflows.shared import ResultArchiveStatus
from ..services.results_utils import upload_result_archive
from ..services.s3 import S3ConfigurationError, S3ServiceError
from . import SCHEDULER
from .jobs import require_scheduler_db_session, with_scheduler_db_session

RESULT_ARCHIVE_BATCH_LIMIT = 20
RESULT_ARCHIVE_RETRY_DELAY = timedelta(minutes=10)
RESULT_ARCHIVE_BUILD_TIMEOUT = timedelta(hours=6)


@with_scheduler_db_session
def queue_pending_result_archives(
    dry_run: bool = False, *, db_session: Session | None = None
) -> None:
    """Queue a separate ZIP build for each synced run awaiting its archive."""
    logger.info("Checking for results that need to be archived....")
    db_session = require_scheduler_db_session(db_session)
    now = datetime.now(UTC)
    if not dry_run:
        WorkflowRun.release_stale_result_archives(
            db_session, started_before=now - RESULT_ARCHIVE_BUILD_TIMEOUT
        )
        db_session.commit()

    # Pending archives where run sync is completed, and
    #   result archive timestamp is missing or timed out
    run_ids = db_session.scalars(
        select(WorkflowRun.id)
        .where(
            WorkflowRun.sync_completed_at.is_not(None),
            WorkflowRun.result_archive_status == ResultArchiveStatus.PENDING,
            or_(
                WorkflowRun.result_archive_timestamp.is_(None),
                WorkflowRun.result_archive_timestamp <= now - RESULT_ARCHIVE_RETRY_DELAY,
            ),
        )
        .order_by(WorkflowRun.sync_completed_at, WorkflowRun.id)
        .limit(RESULT_ARCHIVE_BATCH_LIMIT)
    ).all()
    if dry_run:
        logger.info(f"Dry run - found {len(run_ids)} pending result archive(s).")
        return

    for index, run_id in enumerate(run_ids):
        job_id = f"build_result_archive_{run_id}"
        if SCHEDULER.get_job(job_id, jobstore="memory") is not None:
            continue
        SCHEDULER.add_job(
            build_result_archive,
            id=job_id,
            jobstore="memory",
            executor="result_archives",
            kwargs={"run_id": run_id},
            max_instances=1,
            next_run_time=now + timedelta(seconds=index * 30),
        )
    if run_ids:
        logger.info(f"  Scheduled archiving for {len(run_ids)} runs.")


def claim_result_archive(
    db_session: Session, run_id: UUID, *, started_at: datetime, retry_before: datetime
) -> datetime | None:
    """Start one build and return the result sync timestamp it must archive."""
    return db_session.execute(
        update(WorkflowRun)
        .where(
            WorkflowRun.id == run_id,
            WorkflowRun.sync_completed_at.is_not(None),
            WorkflowRun.result_archive_status == ResultArchiveStatus.PENDING,
            or_(
                WorkflowRun.result_archive_timestamp.is_(None),
                WorkflowRun.result_archive_timestamp <= retry_before,
            ),
        )
        .values(
            result_archive_status=ResultArchiveStatus.BUILDING,
            result_archive_timestamp=started_at,
        )
        .returning(WorkflowRun.sync_completed_at)
        .execution_options(synchronize_session="fetch")
    ).scalar_one_or_none()


def finish_result_archive(
    db_session: Session,
    run_id: UUID,
    *,
    started_at: datetime,
    sync_completed_at: datetime,
    archive_status: ResultArchiveStatus,
    s3_key: str | None = None,
) -> bool:
    """Publish the outcome if this build still owns the current result version."""
    archive_timestamp = sync_completed_at
    if archive_status == ResultArchiveStatus.PENDING:
        archive_timestamp = datetime.now(UTC)
    published_run_id = db_session.execute(
        update(WorkflowRun)
        .where(
            WorkflowRun.id == run_id,
            WorkflowRun.sync_completed_at == sync_completed_at,
            WorkflowRun.result_archive_status == ResultArchiveStatus.BUILDING,
            WorkflowRun.result_archive_timestamp == started_at,
        )
        .values(
            result_archive_status=archive_status,
            result_archive_s3_key=s3_key,
            result_archive_timestamp=archive_timestamp,
        )
        .returning(WorkflowRun.id)
        .execution_options(synchronize_session="fetch")
    ).scalar_one_or_none()
    return published_run_id is not None


@with_scheduler_db_session
def build_result_archive(run_id: UUID, *, db_session: Session | None = None) -> None:
    """Build and publish one synced run's archive."""
    db_session = require_scheduler_db_session(db_session)
    started_at = datetime.now(UTC)
    sync_completed_at = claim_result_archive(
        db_session,
        run_id,
        started_at=started_at,
        retry_before=started_at - RESULT_ARCHIVE_RETRY_DELAY,
    )
    db_session.commit()
    if sync_completed_at is None:
        return

    s3_key = None
    try:
        run = db_session.get(WorkflowRun, run_id)
        if run is None:
            return
        s3_key = asyncio.run(upload_result_archive(db_session, run, settings=get_settings()))
        archive_status = ResultArchiveStatus.READY if s3_key else ResultArchiveStatus.FAILED
        if not s3_key:
            logger.warning(f"No downloadable results to archive for run {run_id}.")
    except OSError, S3ConfigurationError, S3ServiceError:
        db_session.rollback()
        archive_status = ResultArchiveStatus.PENDING
        logger.exception(f"Result archive build for run {run_id} will be retried.")
    except Exception:
        db_session.rollback()
        archive_status = ResultArchiveStatus.FAILED
        logger.exception(f"Result archive build failed for run {run_id}.")

    published = finish_result_archive(
        db_session,
        run_id,
        started_at=started_at,
        sync_completed_at=sync_completed_at,
        archive_status=archive_status,
        s3_key=s3_key,
    )
    db_session.commit()
    if not published:
        logger.info(f"Discarded result archive outcome for superseded build of run {run_id}.")
