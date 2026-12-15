"""Additional tests for Seqera service describe_workflow function."""

from __future__ import annotations

import pytest

from app.services.seqera import (
    SeqeraAPIError,
    describe_workflow,
)


@pytest.mark.asyncio
async def test_describe_workflow_success(mock_settings, respx_mock):
    """Test successful workflow description."""
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "test-token"
    mock_settings.seqera.work_space = "test-workspace"

    respx_mock.get(
        "https://api.seqera.test/workflow/wf-123", params__eq={"workspaceId": "test-workspace"}
    ).respond(
        200,
        json={
            "workflow": {
                "id": "wf-123",
                "runName": "Test Workflow",
                "status": "SUCCEEDED",
            }
        },
    )

    result = await describe_workflow("wf-123", settings=mock_settings)

    assert result["workflow"]["id"] == "wf-123"
    assert result["workflow"]["runName"] == "Test Workflow"


@pytest.mark.asyncio
async def test_describe_workflow_with_custom_workspace(mock_settings, respx_mock):
    """Test workflow description with custom workspace."""
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "test-token"

    workflow = respx_mock.get(
        "https://api.seqera.test/workflow/wf-456", params__eq={"workspaceId": "custom-workspace"}
    ).respond(200, json={"workflow": {"id": "wf-456"}})

    await describe_workflow("wf-456", workspace_id="custom-workspace", settings=mock_settings)

    assert workflow.call_count == 1


@pytest.mark.asyncio
async def test_describe_workflow_api_error_404(mock_settings, respx_mock):
    """Test API error response with 404."""
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "test-token"
    mock_settings.seqera.work_space = "test-workspace"

    respx_mock.get("https://api.seqera.test/workflow/nonexistent").respond(
        404, text="Workflow not found"
    )

    with pytest.raises(SeqeraAPIError) as exc_info:
        await describe_workflow("nonexistent", settings=mock_settings)

    assert "404" in str(exc_info.value)
    assert "Workflow not found" in str(exc_info.value)


@pytest.mark.asyncio
async def test_describe_workflow_api_error_500(mock_settings, respx_mock):
    """Test API error response with 500."""
    mock_settings.seqera.api_url = "https://api.seqera.test"
    mock_settings.seqera.access_token = "test-token"
    mock_settings.seqera.work_space = "test-workspace"

    respx_mock.get("https://api.seqera.test/workflow/wf-error").respond(
        500, text="Server error occurred"
    )

    with pytest.raises(SeqeraAPIError) as exc_info:
        await describe_workflow("wf-error", settings=mock_settings)

    assert "500" in str(exc_info.value)


@pytest.mark.asyncio
async def test_describe_workflow_strips_trailing_slash(mock_settings, respx_mock):
    """Test that trailing slash in API URL is stripped."""
    mock_settings.seqera.api_url = "https://api.seqera.test/"
    mock_settings.seqera.access_token = "test-token"
    mock_settings.seqera.work_space = "test-workspace"

    workflow = respx_mock.get("https://api.seqera.test/workflow/wf-789").respond(
        200, json={"workflow": {"id": "wf-789"}}
    )

    await describe_workflow("wf-789", settings=mock_settings)

    assert workflow.call_count == 1
