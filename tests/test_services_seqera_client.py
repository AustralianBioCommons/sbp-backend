"""Coverage tests for low-level Seqera client helpers."""

from __future__ import annotations

import pytest

from app.services.seqera_client import (
    SeqeraClient,
    cancel_workflow_raw,
    delete_workflow_raw,
    delete_workflows_raw,
    describe_workflow_raw,
    get_workflow_logs_raw,
    list_workflows_raw,
)
from app.services.seqera_errors import SeqeraAPIError


@pytest.mark.asyncio
async def test_seqera_client_post_uses_default_headers(mock_settings, respx_mock):
    mock_settings.seqera.access_token = "token"
    launch = respx_mock.post(
        "https://api.seqera.test/workflow/launch",
        headers={
            "Authorization": "Bearer token",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        json={"launch": {"runName": "test"}},
    ).respond(200, json={"workflowId": "wf-1"})

    client = SeqeraClient(settings=mock_settings)
    response = await client.post(
        "/workflow/launch",
        payload={"launch": {"runName": "test"}},
    )

    assert response.json() == {"workflowId": "wf-1"}
    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_seqera_client_post_headers_override_defaults(mock_settings, respx_mock):
    mock_settings.seqera.access_token = "token"
    launch = respx_mock.post(
        "https://api.seqera.test/workflow/launch",
        headers={
            "Authorization": "Bearer token",
            "Accept": "application/vnd.seqera+json",
            "Content-Type": "application/json",
        },
        json={"launch": {}},
    ).respond(200)

    client = SeqeraClient(settings=mock_settings)
    await client.post(
        "/workflow/launch",
        headers={"Accept": "application/vnd.seqera+json"},
        payload={"launch": {}},
    )

    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_describe_and_list_success(mock_settings, respx_mock):
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "token"

    respx_mock.get("https://api.seqera.test/workflow").respond(200, json={"workflows": []})
    respx_mock.get("https://api.seqera.test/workflow/wf-1").respond(
        200, json={"workflow": {"id": "wf-1"}}
    )
    respx_mock.get("https://api.seqera.test/workflow/wf-1/log").respond(200, json={"entries": []})

    assert await list_workflows_raw(settings=mock_settings) == {"workflows": []}
    assert await describe_workflow_raw("wf-1", settings=mock_settings) == {
        "workflow": {"id": "wf-1"}
    }
    assert await get_workflow_logs_raw("wf-1", settings=mock_settings) == {"entries": []}


@pytest.mark.asyncio
async def test_list_workflows_raw_passes_max_and_search_params(mock_settings, respx_mock):
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "token"
    mock_settings.seqera.work_space = "ws-1"

    workflows = respx_mock.get(
        "https://api.seqera.test/workflow",
        params__eq={"workspaceId": "ws-1", "search": "status:RUNNING", "max": "100"},
        headers={"Authorization": "Bearer token", "Accept": "application/json"},
    ).respond(200, json={"workflows": []})

    result = await list_workflows_raw(
        search_query="status:RUNNING", max_results=100, settings=mock_settings
    )

    assert result == {"workflows": []}
    assert workflows.call_count == 1


@pytest.mark.asyncio
async def test_list_workflows_raw_uses_settings_workspace_when_not_given(mock_settings, respx_mock):
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "token"
    mock_settings.seqera.work_space = "ws-default"

    workflows = respx_mock.get(
        "https://api.seqera.test/workflow",
        params__eq={"workspaceId": "ws-default"},
        headers={"Authorization": "Bearer token", "Accept": "application/json"},
    ).respond(200, json={"workflows": []})

    await list_workflows_raw(settings=mock_settings)

    assert workflows.call_count == 1


@pytest.mark.asyncio
async def test_cancel_and_delete_paths(mock_settings, respx_mock):
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "token"

    cancel = respx_mock.post("https://api.seqera.test/workflow/wf-1/cancel").respond(200)
    delete = respx_mock.delete("https://api.seqera.test/workflow/wf-1").respond(404, text="missing")
    batch_delete = respx_mock.post(
        "https://api.seqera.test/workflow/delete", json={"workflowIds": ["wf-1", "wf-2"]}
    ).respond(200)

    await cancel_workflow_raw("wf-1", settings=mock_settings)
    await delete_workflow_raw("wf-1", settings=mock_settings)
    await delete_workflows_raw(["wf-1", "wf-2"], settings=mock_settings)

    assert cancel.call_count == delete.call_count == batch_delete.call_count == 1


@pytest.mark.asyncio
async def test_cancel_and_delete_errors(mock_settings, respx_mock):
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "token"

    respx_mock.post("https://api.seqera.test/workflow/wf-1/cancel").respond(500, text="err")
    respx_mock.delete("https://api.seqera.test/workflow/wf-1").respond(500, text="err")
    respx_mock.post("https://api.seqera.test/workflow/delete").respond(500, text="err")

    with pytest.raises(SeqeraAPIError):
        await cancel_workflow_raw("wf-1", settings=mock_settings)

    with pytest.raises(SeqeraAPIError):
        await delete_workflow_raw("wf-1", settings=mock_settings)

    with pytest.raises(SeqeraAPIError):
        await delete_workflows_raw(["wf-1"], settings=mock_settings)
