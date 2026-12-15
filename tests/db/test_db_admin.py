"""Tests for DB admin mounting helpers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Generator
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
from sqlalchemy import event, select
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette_admin._types import RequestAction
from starlette_admin.contrib.sqla import Admin
from starlette_admin.exceptions import ActionFailed

from app.config import get_settings
from app.db.admin import (
    _ADMIN_TEMPLATES_DIR,
    _SAFE_RELATION_TEMPLATE,
    AppUserAdmin,
    DataTransferAdmin,
    NciServiceUnitsField,
    QueuedJobAdmin,
    RunInputAdmin,
    RunOutputAdmin,
    S3ObjectAdmin,
    SbpCreditField,
    WorkflowAdmin,
    WorkflowRunAdmin,
    _claims_has_admin_role,
    _decode_admin_pk,
    _mount_db_debug_api,
    mount_db_admin,
    require_admin_access,
)
from app.db.backend_admin import ComputeBackendAdmin
from app.db.models import ComputeBackend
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
from app.routes.dependencies import get_db
from app.services.job_sync import ForceResyncOutcome
from tests.conftest import SettingsNoEnv
from tests.datagen import AppUserFactory, DataTransferFactory, WorkflowRunFactory

DB_ADMIN_REQUIRED_ENV = {
    "AUTH_DOMAIN": "example.auth.test",
    "AUTH_CLIENT_ID": "test-client-id",
    "AUTH_AUDIENCE": "https://example.api.test",
    "DB_ADMIN_AUTH_REDIRECT_URI": "http://localhost:3000/admin/login",
    "DB_ADMIN_SESSION_SECRET": "test-session-secret",
}


def test_is_db_admin_enabled_false_by_default(mocker):
    mocker.patch.dict(os.environ, {}, clear=True)
    # TODO: override get_setttings so it doesn't read from env file
    settings = get_settings()
    assert settings.enable_db_admin is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "TRUE"])
def test_is_db_admin_enabled_true_variants(value, mocker):
    mocker.patch.dict(os.environ, {"ENABLE_DB_ADMIN": value})
    settings = SettingsNoEnv()
    assert settings.enable_db_admin is True


def test_mount_db_admin_does_not_mount_when_disabled(mocker, mock_settings):
    app = FastAPI()
    mount_admin = mocker.patch("app.db.admin._mount_starlette_admin")
    mount_debug = mocker.patch("app.db.admin._mount_db_debug_api")

    mock_settings.enable_db_admin = False
    mount_db_admin(app, mock_settings)

    mount_admin.assert_not_called()
    mount_debug.assert_not_called()


def test_mount_db_admin_mounts_both_when_enabled(mocker, mock_settings):
    app = FastAPI()
    mount_admin = mocker.patch("app.db.admin._mount_starlette_admin")
    mount_debug = mocker.patch("app.db.admin._mount_db_debug_api")

    mock_settings.enable_db_admin = True
    mount_db_admin(app, mock_settings)

    mount_admin.assert_called_once_with(app, mock_settings)
    mount_debug.assert_called_once_with(app)


def test_mount_db_admin_registers_debug_router_before_admin_mount(mocker, mock_settings):
    # Starlette Admin mounts a greedy Mount("/admin"). The /admin/debug APIRoutes
    # must be registered BEFORE it, otherwise the Mount shadows them (routes match
    # in registration order) and they 404. (The /admin/api/system-status router is
    # registered in main.py, also before the mount; covered separately.)
    from starlette.routing import Mount

    def route_contains_path(route, path: str) -> bool:
        route_paths = (getattr(route, "path", None), getattr(route, "path_format", None))
        if path in route_paths:
            return True

        nested_routes = list(getattr(route, "routes", []) or [])
        original_router = getattr(route, "original_router", None)
        nested_routes.extend(getattr(original_router, "routes", []) or [])
        return any(route_contains_path(nested_route, path) for nested_route in nested_routes)

    def route_index(path: str, routes) -> int:
        return next(i for i, route in enumerate(routes) if route_contains_path(route, path))

    app = FastAPI()
    mock_settings.enable_db_admin = True
    mount_db_admin(app, mock_settings)

    mount_index = next(
        i for i, r in enumerate(app.router.routes) if isinstance(r, Mount) and r.path == "/admin"
    )

    assert route_index("/admin/debug/s3-objects", app.router.routes) < mount_index


def _admin_field_names(view) -> list[str]:
    """Field entries may be plain strings or field instances (e.g. DateTimeField)."""
    return [getattr(field, "name", field) for field in view.fields]


def test_app_user_admin_includes_credit_column() -> None:
    field_names = _admin_field_names(AppUserAdmin)
    assert "credit" in field_names
    assert "credit_updated_at" in field_names
    assert "credit_updated_by" in field_names


@pytest.mark.filterwarnings("error::sqlalchemy.exc.SADeprecationWarning")
@pytest.mark.parametrize(
    "term, matches", [("staging-wf-sp", True), ("absent-job", False), (None, True)]
)
def test_run_output_admin_search_matches_by_job_run_name(test_db, term, matches) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|run-output-search",
        name="Run Output Search",
        email="run-output-search@example.com",
    )
    matching_run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="run-output-search-match",
        work_dir="/tmp/run-output-search-match",
        run_name="anne-staging-wf-sp",
    )
    other_run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="run-output-search-other",
        work_dir="/tmp/run-output-search-other",
        run_name="someone-else-job",
    )
    matching_object = S3Object(
        object_key="run-output-search-match/results/report.html",
        uri="s3://bucket/run-output-search-match/results/report.html",
    )
    other_object = S3Object(
        object_key="run-output-search-other/results/report.html",
        uri="s3://bucket/run-output-search-other/results/report.html",
    )
    test_db.add_all([user, matching_run, other_run, matching_object, other_object])
    test_db.flush()
    test_db.add_all(
        [
            RunOutput(run_id=matching_run.id, s3_object_id=matching_object.object_key),
            RunOutput(run_id=other_run.id, s3_object_id=other_object.object_key),
        ]
    )
    test_db.commit()

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )
    request.state.action = RequestAction.LIST

    view = RunOutputAdmin(RunOutput)
    # Exercise inherited scalar-column search as well as the custom job-name search.
    if term is None:
        term = matching_run.id.hex[:8]
    query = view.get_search_query(request, term)
    rows = test_db.scalars(select(RunOutput).where(query)).all()

    assert {row.s3_object_id for row in rows} == (
        {matching_object.object_key} if matches else set()
    )


def test_s3_object_relation_fields_use_safe_relation_template() -> None:
    """Any field pointing at S3Object/RunInput/RunOutput (pks contain "/")
    must use the safe template - the default one 500s on those."""

    def _field(fields: list, name: str):
        return next(f for f in fields if getattr(f, "name", None) == name)

    assert _field(RunOutputAdmin.fields, "s3_object").display_template == _SAFE_RELATION_TEMPLATE
    assert _field(RunInputAdmin.fields, "s3_object").display_template == _SAFE_RELATION_TEMPLATE
    assert _field(S3ObjectAdmin.fields, "run_inputs").display_template == _SAFE_RELATION_TEMPLATE
    assert _field(S3ObjectAdmin.fields, "run_outputs").display_template == _SAFE_RELATION_TEMPLATE
    # WorkflowRun's pk is a plain UUID, so it doesn't need the override.
    assert _field(RunOutputAdmin.fields, "run").display_template != _SAFE_RELATION_TEMPLATE


def test_safe_relation_template_renders_href_from_detail_url_not_raw_pk() -> None:
    """Must build the href from the pre-computed _meta.detailUrl, not the
    foreign model's raw (slash-containing) pk. A long repr (a full S3 key)
    must be truncated with CSS, not left to overflow the page - full value
    stays reachable via the title attribute."""
    env = Environment(loader=FileSystemLoader(_ADMIN_TEMPLATES_DIR))
    template = env.get_template(_SAFE_RELATION_TEMPLATE)

    long_key = "run-id/colabfold/job/some_very_long_descriptive_output_filename.tsv"
    data = {
        "object_key": long_key,
        "_meta": {
            "repr": long_key,
            "detailUrl": "http://testserver/admin/s3-object/detail/ENCODED",
        },
    }
    html = template.render(field=SimpleNamespace(multiple=False), data=data)

    assert 'href="http://testserver/admin/s3-object/detail/ENCODED"' in html
    assert "text-truncate" in html
    assert f'title="{long_key}"' in html
    # text-truncate alone doesn't clip inside a flex container (the item's
    # default min-width:auto keeps it at full content width) - min-width:0
    # is required for max-width to actually take effect.
    assert "min-width: 0" in html


def test_detail_template_truncates_card_title_pk() -> None:
    """Overridden from starlette_admin's own detail.html: the page heading
    (`#{{ obj[pk] }}`) is a flex item next to the Edit/Delete actions and
    used to render a long pk (e.g. a composite RunOutput pk with an S3 key
    in it) unbounded, pushing those actions out of frame."""
    detail_template_path = Path(_ADMIN_TEMPLATES_DIR) / "detail.html"
    html = detail_template_path.read_text()

    assert 'class="card-title text-truncate"' in html
    assert "min-width: 0" in html
    assert 'title="{{ obj[pk] }}"' in html


def test_data_transfer_admin_includes_expected_columns() -> None:
    field_names = _admin_field_names(DataTransferAdmin)
    assert "workflow_run" in field_names
    assert "direction" in field_names
    assert "provider" in field_names
    assert "source_location" in field_names
    assert "destination_location" in field_names
    assert "recursive" in field_names
    assert "transfer_id" in field_names
    assert "status" in field_names
    assert "created_at" in field_names


async def test_data_transfer_admin_retry_action_resets_failed_output_transfer(test_db) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|data-transfer-admin",
        name="Data Transfer Admin",
        email="data-transfer-admin@example.com",
    )
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="admin-retry-run",
        work_dir="/tmp/admin-retry-run",
    )
    failed_output = DataTransfer(
        workflow_run_id=run.id,
        direction="output",
        provider="globus",
        source_location="/test/output/admin-retry-run/reports/",
        destination_location="s3://bucket/results/admin-retry-run/reports/",
        recursive=True,
        transfer_id="task-stale",
        status="failed",
        error_message="no such file",
    )
    test_db.add_all([user, run, failed_output])
    test_db.commit()

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )
    request.state.session = test_db
    request.state.action = RequestAction.ROW_ACTION

    view = DataTransferAdmin(DataTransfer)

    request.state.action = RequestAction.DETAIL
    actions = await view.get_all_row_actions(request)
    assert "retry_output_transfer" in {action["name"] for action in actions}

    request.state.action = RequestAction.ROW_ACTION
    message = await view.handle_row_action(
        request,
        str(failed_output.id),
        "retry_output_transfer",
    )

    assert message == "Output transfer reset to pending."
    test_db.refresh(failed_output)
    assert failed_output.status == "pending"
    assert failed_output.transfer_id is None
    assert failed_output.error_message is None


async def test_data_transfer_admin_retry_action_rejects_non_failed_output(test_db) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|data-transfer-admin-reject",
        name="Data Transfer Admin Reject",
        email="data-transfer-admin-reject@example.com",
    )
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="admin-retry-reject-run",
        work_dir="/tmp/admin-retry-reject-run",
    )
    failed_input = DataTransfer(
        workflow_run_id=run.id,
        direction="input",
        provider="globus",
        source_location="s3://bucket/input.csv",
        destination_location="/test/input/admin-retry-reject-run/input.csv",
        recursive=False,
        transfer_id="task-input",
        status="failed",
        error_message="input failed",
    )
    test_db.add_all([user, run, failed_input])
    test_db.commit()

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )
    request.state.session = test_db
    request.state.action = RequestAction.ROW_ACTION

    view = DataTransferAdmin(DataTransfer)
    with pytest.raises(ActionFailed, match="Only failed Globus output transfers"):
        await view.handle_row_action(
            request,
            str(failed_input.id),
            "retry_output_transfer",
        )

    test_db.refresh(failed_input)
    assert failed_input.status == "failed"
    assert failed_input.transfer_id == "task-input"
    assert failed_input.error_message == "input failed"


async def test_data_transfer_admin_batch_retry_action_resets_selected_failed_outputs(
    test_db,
) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|data-transfer-admin-batch",
        name="Data Transfer Admin Batch",
        email="data-transfer-admin-batch@example.com",
    )
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="admin-batch-retry-run",
        work_dir="/tmp/admin-batch-retry-run",
    )
    failed_output_1 = DataTransfer(
        workflow_run_id=run.id,
        direction="output",
        provider="globus",
        source_location="/test/output/admin-batch-retry-run/reports/",
        destination_location="s3://bucket/results/admin-batch-retry-run/reports/",
        recursive=True,
        transfer_id="task-stale-1",
        status="failed",
        error_message="missing report",
    )
    failed_output_2 = DataTransfer(
        workflow_run_id=run.id,
        direction="output",
        provider="globus",
        source_location="/test/output/admin-batch-retry-run/metrics/",
        destination_location="s3://bucket/results/admin-batch-retry-run/metrics/",
        recursive=True,
        transfer_id="task-stale-2",
        status="failed",
        error_message="missing metrics",
    )
    completed_output = DataTransfer(
        workflow_run_id=run.id,
        direction="output",
        provider="globus",
        source_location="/test/output/admin-batch-retry-run/logs/",
        destination_location="s3://bucket/results/admin-batch-retry-run/logs/",
        recursive=True,
        transfer_id="task-ok",
        status="completed",
        error_message=None,
    )
    failed_input = DataTransfer(
        workflow_run_id=run.id,
        direction="input",
        provider="globus",
        source_location="s3://bucket/input.csv",
        destination_location="/test/input/admin-batch-retry-run/input.csv",
        recursive=False,
        transfer_id="task-input",
        status="failed",
        error_message="input failed",
    )
    test_db.add_all([user, run, failed_output_1, failed_output_2, completed_output, failed_input])
    test_db.commit()

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )
    request.state.session = test_db
    request.state.action = RequestAction.ACTION

    view = DataTransferAdmin(DataTransfer)

    actions = await view.get_all_actions(request)
    assert "retry_output_transfers" in {action["name"] for action in actions}

    message = await view.handle_action(
        request,
        [
            str(failed_output_1.id),
            str(failed_output_2.id),
            str(completed_output.id),
            str(failed_input.id),
        ],
        "retry_output_transfers",
    )

    assert message == "2 output transfers reset to pending."
    for failed_output in (failed_output_1, failed_output_2):
        test_db.refresh(failed_output)
        assert failed_output.status == "pending"
        assert failed_output.transfer_id is None
        assert failed_output.error_message is None

    test_db.refresh(completed_output)
    assert completed_output.status == "completed"
    assert completed_output.transfer_id == "task-ok"

    test_db.refresh(failed_input)
    assert failed_input.status == "failed"
    assert failed_input.transfer_id == "task-input"
    assert failed_input.error_message == "input failed"


def test_workflow_run_admin_renames_service_usage_and_adds_sbp_credit() -> None:
    field_names = _admin_field_names(WorkflowRunAdmin)
    assert "service_usage" in field_names
    assert "sbp_credit" in field_names

    fields_by_name = {getattr(f, "name", f): f for f in WorkflowRunAdmin.fields}
    assert fields_by_name["service_usage"].label == "NCI Service Units"
    assert fields_by_name["sbp_credit"].label == "SBP Credit"


def test_workflow_run_admin_sbp_credit_excluded_from_forms() -> None:
    # sbp_credit is computed, not stored, so it must not appear on create/edit forms.
    assert "sbp_credit" in WorkflowRunAdmin.exclude_fields_from_create
    assert "sbp_credit" in WorkflowRunAdmin.exclude_fields_from_edit


def test_workflow_run_admin_sbp_credit_not_sortable() -> None:
    # sbp_credit has no backing column, so a click on its list-view column
    # header must not offer to sort by it (that would 500 — starlette-admin
    # would try to build an ORDER BY clause against a nonexistent column).
    assert "sbp_credit" not in WorkflowRunAdmin.sortable_fields


def _admin_action_request(action: RequestAction) -> Request:
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
        }
    )
    request.state.action = action
    return request


@pytest.mark.parametrize("transfer_count", [0, 3, 1001])
async def test_workflow_run_detail_limits_transfer_links(
    test_db, test_engine, persistent_models, transfer_count
) -> None:
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(owner_user_id=user.id, workflow_id=None)
    other_run = WorkflowRunFactory.create_sync(owner_user_id=user.id, workflow_id=None)
    transfers = DataTransferFactory.batch(
        transfer_count,
        workflow_run_id=run.id,
        direction="output",
        provider="s3",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        error_message="Large transfer error " * 1000,
    )
    test_db.add_all(transfers)
    DataTransferFactory.create_sync(workflow_run_id=other_run.id)
    test_db.commit()
    run_id = run.id
    expected_ids = sorted((transfer.id for transfer in transfers), reverse=True)[:10]
    test_db.expunge_all()

    app = FastAPI()
    admin = Admin(test_engine, templates_dir=_ADMIN_TEMPLATES_DIR)
    for view in (
        WorkflowRunAdmin(WorkflowRun),
        AppUserAdmin(AppUser),
        WorkflowAdmin(Workflow),
        ComputeBackendAdmin(ComputeBackend, identity="compute-backend"),
        DataTransferAdmin(DataTransfer),
        QueuedJobAdmin(QueuedJob),
    ):
        admin.add_view(view)
    admin.mount_to(app)
    statements = []

    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(test_engine, "before_cursor_execute", capture_sql)
    try:
        with TestClient(app) as client:
            response = client.get(f"/admin/workflow-run/detail/{run_id}")
    finally:
        event.remove(test_engine, "before_cursor_execute", capture_sql)

    assert response.status_code == 200
    assert f"Showing {min(transfer_count, 10)} of " in response.text
    count_link = re.search(rf'href="([^"]+)">{transfer_count} transfers</a>', response.text)
    assert count_link is not None
    list_url = unescape(count_link[1])
    assert urlsplit(list_url).path == "/admin/data-transfer/list"
    filter_state = json.loads(parse_qs(urlsplit(list_url).query)["searchBuilder"][0])
    assert filter_state == {
        "logic": "AND",
        "criteria": [
            {
                "condition": "=",
                "data": "Workflow run id",
                "origData": "workflow_run_id",
                "type": "string",
                "value": [str(run_id)],
            }
        ],
    }
    assert response.text.count("/admin/data-transfer/detail/") == min(transfer_count, 10)
    link_positions = [
        response.text.index(f"/admin/data-transfer/detail/{transfer_id}")
        for transfer_id in expected_ids
    ]
    assert link_positions == sorted(link_positions)
    assert "Large transfer error" not in response.text
    transfer_queries = [statement for statement in statements if "data_transfers" in statement]
    assert len(transfer_queries) == 2
    assert all("JOIN" not in statement for statement in transfer_queries)
    assert all("error_message" not in statement for statement in transfer_queries)
    assert all("source_location" not in statement for statement in transfer_queries)
    assert all("destination_location" not in statement for statement in transfer_queries)
    assert any("LIMIT" in statement for statement in transfer_queries)

    with TestClient(app) as client:
        list_response = client.get(list_url)
        assert list_response.status_code == 200
        assert '"stateSave": true' in list_response.text

        unfiltered_response = client.get("/admin/api/data-transfer", params={"limit": 10})
        assert unfiltered_response.status_code == 200
        assert unfiltered_response.json()["total"] == transfer_count + 1

    request = _admin_action_request(RequestAction.LIST)
    request.state.session = test_db
    view = DataTransferAdmin(DataTransfer)
    where = {"and": [{"workflow_run_id": {"eq": run_id}}, {"provider": {"eq": "s3"}}]}
    assert view._validate_where(request, where) is None
    assert await view.count(request, where=where) == transfer_count
    for offset in (0, 10):
        page = await view.find_all(request, skip=offset, limit=10, where=where)
        assert len(page) == min(max(transfer_count - offset, 0), 10)
        assert all(transfer.workflow_run_id == run_id for transfer in page)


async def test_workflow_run_admin_force_resync_row_action_resyncs_succeeded_run(
    test_db, mocker
) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|force-resync-row",
        name="Force Resync Row",
        email="force-resync-row@example.com",
    )
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-row-run",
        work_dir="/tmp/force-resync-row-run",
        seqera_final_status="SUCCEEDED",
    )
    test_db.add_all([user, run])
    test_db.commit()

    force_resync = mocker.patch(
        "app.db.admin.force_resync_run_outputs",
        new_callable=AsyncMock,
        return_value=ForceResyncOutcome(ready=True, outputs_synced=3),
    )

    request = _admin_action_request(RequestAction.ROW_ACTION)
    request.state.session = test_db

    view = WorkflowRunAdmin(WorkflowRun)
    message = await view.handle_row_action(request, str(run.id), "force_resync_outputs")

    assert message == "1 run(s) resynced (3 output(s) found)."
    force_resync.assert_called_once()
    args, _kwargs = force_resync.call_args
    assert args[0] is test_db
    assert args[1].id == run.id


async def test_workflow_run_admin_force_resync_row_action_rejects_non_succeeded_run(
    test_db, mocker
) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|force-resync-row-reject",
        name="Force Resync Row Reject",
        email="force-resync-row-reject@example.com",
    )
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-row-reject-run",
        work_dir="/tmp/force-resync-row-reject-run",
        seqera_final_status="RUNNING",
    )
    test_db.add_all([user, run])
    test_db.commit()

    force_resync = mocker.patch("app.db.admin.force_resync_run_outputs", new_callable=AsyncMock)

    request = _admin_action_request(RequestAction.ROW_ACTION)
    request.state.session = test_db

    view = WorkflowRunAdmin(WorkflowRun)
    with pytest.raises(ActionFailed, match="only SUCCEEDED runs"):
        await view.handle_row_action(request, str(run.id), "force_resync_outputs")

    force_resync.assert_not_called()


async def test_workflow_run_admin_force_resync_batch_action_reports_counts(test_db, mocker) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|force-resync-batch",
        name="Force Resync Batch",
        email="force-resync-batch@example.com",
    )
    succeeded_ok = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-batch-ok",
        work_dir="/tmp/force-resync-batch-ok",
        seqera_final_status="SUCCEEDED",
    )
    succeeded_err = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-batch-err",
        work_dir="/tmp/force-resync-batch-err",
        seqera_final_status="SUCCEEDED",
    )
    succeeded_new_transfer = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-batch-new-transfer",
        work_dir="/tmp/force-resync-batch-new-transfer",
        seqera_final_status="SUCCEEDED",
    )
    still_running = WorkflowRun(
        id=uuid4(),
        owner_user_id=user.id,
        seqera_run_id="force-resync-batch-running",
        work_dir="/tmp/force-resync-batch-running",
        seqera_final_status="RUNNING",
    )
    test_db.add_all([user, succeeded_ok, succeeded_err, succeeded_new_transfer, still_running])
    test_db.commit()

    async def fake_force_resync(db, run, *, suppress_s3_errors=True, settings=None):
        if run.id == succeeded_ok.id:
            return ForceResyncOutcome(ready=True, outputs_synced=2)
        if run.id == succeeded_err.id:
            raise RuntimeError("s3 boom")
        if run.id == succeeded_new_transfer.id:
            return ForceResyncOutcome(ready=False, outputs_synced=0)
        raise AssertionError("force_resync_run_outputs called for a skipped run")

    mocker.patch(
        "app.db.admin.force_resync_run_outputs",
        new=AsyncMock(side_effect=fake_force_resync),
    )

    request = _admin_action_request(RequestAction.ACTION)
    request.state.session = test_db

    view = WorkflowRunAdmin(WorkflowRun)
    message = await view.handle_action(
        request,
        [
            str(succeeded_ok.id),
            str(succeeded_err.id),
            str(succeeded_new_transfer.id),
            str(still_running.id),
        ],
        "force_resync_outputs",
    )

    assert message == (
        "1 run(s) resynced (2 output(s) found), "
        "1 submitted new output transfer(s), not yet ready to resync, "
        "1 skipped (not completed), 1 errored."
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (12.0, 12.0),
        (12.001, 12.0),
        (12.34, 12.34),
        (12.345, 12.35),
        (0.07, 0.07),
        (0.56, 0.56),
        (2.18, 2.18),
    ],
)
async def test_nci_service_units_field_rounds_for_list_and_detail(raw, expected) -> None:
    field = NciServiceUnitsField("service_usage", label="NCI Service Units")
    for action in (RequestAction.LIST, RequestAction.DETAIL):
        assert await field.serialize_value(None, raw, action) == expected


async def test_nci_service_units_field_keeps_raw_precision_on_forms() -> None:
    field = NciServiceUnitsField("service_usage", label="NCI Service Units")
    for action in (RequestAction.CREATE, RequestAction.EDIT):
        assert await field.serialize_value(None, 12.001, action) == 12.001


async def test_sbp_credit_field_reads_persisted_credit_cost() -> None:
    """Reads WorkflowRun.credit_cost directly (set at launch), not recomputed —
    works the same for every category, including bulk/interaction-screening,
    which have no final_design_count to recompute from."""
    field = SbpCreditField("sbp_credit", label="SBP Credit")
    de_novo_run = SimpleNamespace(credit_cost=12)
    bulk_run = SimpleNamespace(credit_cost=5)

    assert await field.parse_obj(None, de_novo_run) == 12
    assert await field.parse_obj(None, bulk_run) == 5


async def test_sbp_credit_field_is_none_when_uncosted() -> None:
    """None when the run was uncosted at launch (credit_cost persisted as
    None, e.g. credits were disabled)."""
    field = SbpCreditField("sbp_credit", label="SBP Credit")
    uncosted_run = SimpleNamespace(credit_cost=None)

    assert await field.parse_obj(None, uncosted_run) is None


def test_app_user_admin_credit_audit_fields_are_read_only_on_forms() -> None:
    # The audit columns are stamped automatically, so they must not be editable
    # via the create/edit forms.
    assert "credit_updated_at" in AppUserAdmin.exclude_fields_from_create
    assert "credit_updated_by" in AppUserAdmin.exclude_fields_from_create
    assert "credit_updated_at" in AppUserAdmin.exclude_fields_from_edit
    assert "credit_updated_by" in AppUserAdmin.exclude_fields_from_edit


async def test_app_user_admin_before_edit_stamps_credit_change(test_db) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|credit-edit",
        name="Credit Edit",
        email="credit-edit@example.com",
        credit=0,
    )
    test_db.add(user)
    test_db.commit()

    view = AppUserAdmin(AppUser)
    user.credit = 500
    await view.before_edit(None, {}, user)

    assert user.credit == 500
    assert user.credit_updated_by == "admin dashboard"
    assert user.credit_updated_at is not None


async def test_app_user_admin_before_edit_skips_when_credit_unchanged(test_db) -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|credit-noedit",
        name="Credit NoEdit",
        email="credit-noedit@example.com",
        credit=100,
    )
    test_db.add(user)
    test_db.commit()

    view = AppUserAdmin(AppUser)
    # Editing an unrelated field must not stamp the credit audit columns.
    user.name = "Renamed"
    await view.before_edit(None, {}, user)

    assert user.credit_updated_by is None
    assert user.credit_updated_at is None


async def test_app_user_admin_before_create_stamps_when_credit_set() -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|credit-create",
        name="Credit Create",
        email="credit-create@example.com",
        credit=250,
    )

    await AppUserAdmin(AppUser).before_create(None, {}, user)

    assert user.credit_updated_by == "admin dashboard"
    assert user.credit_updated_at is not None


async def test_app_user_admin_before_create_skips_when_no_credit() -> None:
    user = AppUser(
        id=uuid4(),
        auth0_user_id="auth0|credit-create-zero",
        name="Credit Create Zero",
        email="credit-create-zero@example.com",
        credit=0,
    )

    await AppUserAdmin(AppUser).before_create(None, {}, user)

    assert user.credit_updated_by is None
    assert user.credit_updated_at is None


async def test_admin_s3_object_relation_serializes_url_safe_detail_url() -> None:
    async def detail_endpoint(request: Request) -> Response:
        _ = request
        return Response("ok")

    app = Starlette(
        routes=[
            Route("/admin/{identity}/{pk}", detail_endpoint, name="admin:detail"),
            Route("/admin/{identity}/{pk}/edit", detail_endpoint, name="admin:edit"),
        ]
    )
    app.state.ROUTE_NAME = "admin"
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("testclient", 123),
            "router": app.router,
            "app": app,
        }
    )
    request.state.action = RequestAction.API

    s3_view = S3ObjectAdmin(S3Object)
    run_output_view = RunOutputAdmin(RunOutput)
    run_output_view._find_foreign_model = lambda identity: s3_view

    object_key = "Anne_test/ranker/Anne_test_final_design_stats.csv"
    s3_object = S3Object(object_key=object_key, uri=f"s3://bucket/{object_key}")
    run_output = RunOutput(run_id=uuid4(), s3_object_id=object_key)
    run_output.s3_object = s3_object

    serialized = await run_output_view.serialize(
        run_output,
        request,
        RequestAction.API,
        include_relationships=True,
    )

    detail_url = serialized["s3_object"]["_meta"]["detailUrl"]
    encoded_pk = detail_url.rsplit("/", 1)[-1]

    assert object_key not in detail_url
    assert _decode_admin_pk(encoded_pk) == object_key

    row_view_url = s3_view.row_action_1_view(request, object_key)
    row_edit_url = s3_view.row_action_2_edit(request, object_key)

    assert object_key not in row_view_url
    assert object_key not in row_edit_url
    assert _decode_admin_pk(row_view_url.rsplit("/", 1)[-1]) == object_key
    assert _decode_admin_pk(row_edit_url.removesuffix("/edit").rsplit("/", 1)[-1]) == object_key


def test_mount_db_debug_api_endpoints(test_db) -> None:
    # Seed minimal rows so debug endpoints have data to return.
    user_id = uuid4()
    user = AppUser(
        id=user_id,
        auth0_user_id="auth0|admin-debug-test",
        name="Admin Debug Test",
        email="admin-debug@example.com",
    )
    s3_object = S3Object(
        object_key="Anne_test/ranker/Anne_test_final_design_stats.csv",
        uri="s3://bucket/Anne_test/ranker/Anne_test_final_design_stats.csv",
        version_id=None,
        size_bytes=123,
    )
    run_id = uuid4()
    run = WorkflowRun(
        id=run_id,
        workflow_id=None,
        owner_user_id=user_id,
        seqera_run_id="seed-run",
        run_name="seed-run-name",
        binder_name="PDL1",
        work_dir="/tmp/seed-run",
    )
    input_transfer = DataTransfer(
        workflow_run_id=run_id,
        direction="input",
        provider="s3",
        source_location=s3_object.uri,
        destination_location="/tmp/seed-run",
        recursive=False,
    )
    output_transfer = DataTransfer(
        workflow_run_id=run_id,
        direction="output",
        provider="s3",
        source_location="/tmp/seed-run",
        destination_location=s3_object.uri,
        recursive=False,
    )
    run_input = RunInput(
        run_id=run_id, s3_object_id=s3_object.object_key, data_transfer=input_transfer
    )
    run_output = RunOutput(
        run_id=run_id, s3_object_id=s3_object.object_key, data_transfer=output_transfer
    )

    test_db.add(user)
    test_db.add(s3_object)
    test_db.add(run)
    test_db.add(input_transfer)
    test_db.add(output_transfer)
    test_db.add(run_input)
    test_db.add(run_output)
    test_db.commit()

    app = FastAPI()

    def _override_get_db() -> Generator:
        yield test_db

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[require_admin_access] = lambda: {"sub": "auth0|admin"}
    _mount_db_debug_api(app)

    with TestClient(app) as client:
        s3_resp = client.get("/admin/debug/s3-objects?limit=10&offset=0")
        inputs_resp = client.get("/admin/debug/run-inputs?limit=10&offset=0")
        outputs_resp = client.get("/admin/debug/run-outputs?limit=10&offset=0")

    assert s3_resp.status_code == 200
    assert inputs_resp.status_code == 200
    assert outputs_resp.status_code == 200

    s3_json = s3_resp.json()
    inputs_json = inputs_resp.json()
    outputs_json = outputs_resp.json()

    assert s3_json["total"] >= 1
    assert any(item["object_key"] == s3_object.object_key for item in s3_json["items"])
    assert inputs_json["total"] >= 1
    assert any(item["run_id"] == str(run_id) for item in inputs_json["items"])
    assert outputs_json["total"] >= 1
    assert any(item["run_id"] == str(run_id) for item in outputs_json["items"])


def test_claims_has_admin_role_from_direct_claim(mock_settings) -> None:
    required_role = "biocommons/role/sbp/admin"
    roles_claim_name = "https://biocommons.org.au/roles"
    mock_settings.auth.required_role = required_role
    mock_settings.admin.roles_claim = roles_claim_name
    claims = {roles_claim_name: [required_role]}
    assert _claims_has_admin_role(claims, mock_settings) is True


def test_claims_has_admin_role_from_roles_claim_list(mocker, mock_settings) -> None:
    required = "biocommons/role/sbp/admin"
    roles_claim_name = "https://biocommons.org.au/roles"
    mock_settings.auth.required_role = required
    mock_settings.admin.roles_claim = roles_claim_name
    claims = {roles_claim_name: [required, "biocommons/role/sbp/user"]}
    assert _claims_has_admin_role(claims, mock_settings) is True


def test_claims_has_admin_role_missing(mocker, mock_settings) -> None:
    required = "biocommons/role/sbp/admin"
    roles_claim_name = "https://biocommons.org.au/roles"
    mock_settings.auth.required_role = required
    mock_settings.admin.roles_claim = roles_claim_name
    claims = {roles_claim_name: ["something/else"]}
    assert _claims_has_admin_role(claims, mock_settings) is False
