import pytest

from app import run_scheduler
from app.scheduler import result_archive


class SchedulerStopped(Exception):
    pass


class RecordingScheduler:
    """
    Fake scheduler to check for expected calls.
    """

    def __init__(self, *, stop_on_start: bool = False):
        self.added_jobs = []
        self.events = []
        self.running = False
        self.stop_on_start = stop_on_start

    def add_job(self, func, **job_config):
        self.events.append(("add_job", job_config["id"]))
        self.added_jobs.append((func, job_config))

    def start(self):
        self.events.append(("start", None))
        self.running = True
        if self.stop_on_start:
            raise SchedulerStopped

    def get_job(self, job_id, **kwargs):
        return job_id in self.added_jobs

    def shutdown(self):
        self.events.append(("shutdown", None))
        self.running = False


def test_main_adds_expected_jobs_and_starts_scheduler(monkeypatch):
    scheduler = RecordingScheduler()
    monkeypatch.setattr(run_scheduler, "SCHEDULER", scheduler)

    run_scheduler.main(dry_run=True)

    assert [job_config["id"] for _, job_config in scheduler.added_jobs] == [
        "refresh_seqera_health_status",
        "promote_staging_jobs",
        "submit_pending_jobs",
        "sync_completed_workflow_runs",
        "queue_pending_result_archives",
        "sync_data_transfers",
        "sync_workflow_repo_staging",
        "refresh_gadi_pbs_jobs",
        "refresh_user_credits",
    ]

    (
        health_check_job,
        promote_job,
        submit_job,
        sync_job,
        archive_queue_job,
        data_transfer_job,
        repo_staging_job,
        gadi_pbs_jobs_job,
        refresh_job,
    ) = scheduler.added_jobs
    health_check_func, health_check_config = health_check_job
    assert health_check_func is run_scheduler.refresh_seqera_health_status
    assert health_check_config["kwargs"] == {"dry_run": True}
    assert health_check_config["jobstore"] == "memory"
    assert health_check_config["trigger"] is run_scheduler.HEALTH_CHECK_INTERVAL

    promote_func, promote_config = promote_job
    assert promote_func is run_scheduler.promote_staging_jobs
    assert promote_config["kwargs"] == {"dry_run": True}
    assert promote_config["jobstore"] == "memory"
    assert promote_config["trigger"] is run_scheduler.SUBMIT_INTERVAL
    assert promote_config["max_instances"] == 1

    submit_func, submit_config = submit_job
    assert submit_func is run_scheduler.submit_pending_jobs
    assert submit_config["kwargs"] == {"dry_run": True}
    assert submit_config["jobstore"] == "memory"
    assert submit_config["trigger"] is run_scheduler.SUBMIT_INTERVAL
    promotion_time = promote_config["next_run_time"]
    submission_time = submit_config["next_run_time"]
    assert submission_time - promotion_time == run_scheduler.STAGING_CHECK_LEAD_TIME
    for _ in range(2):
        promotion_time = promote_config["trigger"].get_next_fire_time(
            promotion_time, promotion_time
        )
        submission_time = submit_config["trigger"].get_next_fire_time(
            submission_time, submission_time
        )
        assert submission_time - promotion_time == run_scheduler.STAGING_CHECK_LEAD_TIME

    sync_func, sync_config = sync_job
    assert sync_func is run_scheduler.sync_completed_workflow_runs
    assert sync_config["kwargs"] == {"dry_run": True}
    assert sync_config["jobstore"] == "memory"
    assert sync_config["trigger"] is run_scheduler.SYNC_INTERVAL

    archive_queue_func, archive_queue_config = archive_queue_job
    assert archive_queue_func is result_archive.queue_pending_result_archives
    assert archive_queue_config["kwargs"] == {"dry_run": True}
    assert archive_queue_config["jobstore"] == "memory"
    assert archive_queue_config["trigger"] is run_scheduler.RESULT_ARCHIVE_QUEUE_INTERVAL
    assert archive_queue_config["max_instances"] == 1

    data_transfer_func, data_transfer_config = data_transfer_job
    assert data_transfer_func is run_scheduler.sync_data_transfers
    assert data_transfer_config["kwargs"] == {"dry_run": True}
    assert data_transfer_config["jobstore"] == "memory"
    assert data_transfer_config["trigger"] is run_scheduler.DATA_TRANSFER_SYNC_INTERVAL

    repo_staging_func, repo_staging_config = repo_staging_job
    assert repo_staging_func is run_scheduler.sync_workflow_repo_staging
    assert repo_staging_config["kwargs"] == {"dry_run": True}
    assert repo_staging_config["jobstore"] == "memory"
    assert repo_staging_config["trigger"] is run_scheduler.REPO_STAGING_SYNC_INTERVAL

    gadi_pbs_jobs_func, gadi_pbs_jobs_config = gadi_pbs_jobs_job
    assert gadi_pbs_jobs_func is run_scheduler.refresh_gadi_pbs_jobs
    assert gadi_pbs_jobs_config["kwargs"] == {"dry_run": True}
    assert gadi_pbs_jobs_config["jobstore"] == "memory"
    assert gadi_pbs_jobs_config["trigger"] is run_scheduler.GADI_PBS_JOBS_SYNC_INTERVAL

    refresh_func, refresh_config = refresh_job
    assert refresh_func is run_scheduler.refresh_user_credits
    assert refresh_config["jobstore"] == "db"
    assert refresh_config["trigger"] == run_scheduler.MONTHLY_TRIGGER

    assert scheduler.events == [
        ("add_job", "refresh_seqera_health_status"),
        ("add_job", "promote_staging_jobs"),
        ("add_job", "submit_pending_jobs"),
        ("add_job", "sync_completed_workflow_runs"),
        ("add_job", "queue_pending_result_archives"),
        ("add_job", "sync_data_transfers"),
        ("add_job", "sync_workflow_repo_staging"),
        ("add_job", "refresh_gadi_pbs_jobs"),
        ("add_job", "refresh_user_credits"),
        ("start", None),
        ("shutdown", None),
    ]


def test_main_shuts_down_scheduler_after_start_stops(monkeypatch):
    scheduler = RecordingScheduler(stop_on_start=True)
    monkeypatch.setattr(run_scheduler, "SCHEDULER", scheduler)

    with pytest.raises(SchedulerStopped):
        run_scheduler.main()

    assert scheduler.events[-2:] == [("start", None), ("shutdown", None)]
    assert scheduler.running is False
