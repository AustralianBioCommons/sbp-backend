"""Coverage tests for route dependencies."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture
from sqlalchemy.exc import IntegrityError

from app.db.models.core import AppUser
from app.routes.dependencies import (
    USERINFO_CACHE,
    get_current_user_id,
    get_temp_file_path,
    require_agent_health_permission,
)


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (None, 200),
        (HTTPException(status_code=400, detail="Invalid request"), 400),
        (RuntimeError("Request failed"), 500),
    ],
)
def test_temp_file_dependency_keeps_file_for_response_and_cleans_up(error, expected_status):
    app = FastAPI()
    paths: list[Path] = []
    content = b"temporary download\n" * 10_000

    @app.get("/download")
    def download(path: Path = Depends(get_temp_file_path, scope="request")):
        paths.append(path)
        assert path.is_file()
        assert path.read_bytes() == b""
        path.write_bytes(content)
        if error is not None:
            raise error
        return FileResponse(path, filename="download.txt")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/download")

    assert response.status_code == expected_status
    assert len(paths) == 1
    assert not paths[0].exists()
    if error is None:
        assert response.content == content
        assert response.headers["content-disposition"] == 'attachment; filename="download.txt"'


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _DB:
    def __init__(self, value):
        self.value = value
        self.added = []
        self.committed = False
        self.rolled_back = False

    def execute(self, *_args, **_kwargs):
        return _Result(self.value)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def test_get_current_user_id_missing_header(monkeypatch: pytest.MonkeyPatch, mock_settings):
    # HTTPBearer will automatically raise 403 for missing credentials
    # So we test with empty credentials
    monkeypatch.setenv("AUTH_DOMAIN", "dev.login.aai.test.biocommons.org.au")
    monkeypatch.setenv("AUTH_AUDIENCE", "https://api.example.test")
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="")
    with pytest.raises(HTTPException) as exc:
        get_current_user_id(credentials, _DB(None), mock_settings)
    assert exc.value.status_code == 401


def test_get_current_user_id_success(mocker: MockerFixture, mock_settings):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims", return_value={"sub": "auth0|x"}
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    user = SimpleNamespace(id="u-1", name="Existing User", email="existing@example.com")
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    assert get_current_user_id(credentials, _DB(user), mock_settings) == "u-1"


def test_get_current_user_id_unknown_user_auto_creates(mocker: MockerFixture, mock_settings):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|x", "name": "Test User", "email": "Test@Example.com"},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    db = _DB(None)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    _ = get_current_user_id(credentials, db, mock_settings)
    assert db.committed is True
    assert len(db.added) == 1
    created_user = db.added[0]
    assert created_user.auth0_user_id == "auth0|x"
    assert created_user.name == "Test User"
    assert created_user.email == "test@example.com"


def test_get_current_user_id_unknown_user_without_email_uses_fallback(
    mocker: MockerFixture, mock_settings
):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|no-email"},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    db = _DB(None)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    _ = get_current_user_id(credentials, db, mock_settings)
    created_user = db.added[0]
    assert created_user.email == "auth0_no-email@unknown.local"


def test_get_current_user_id_race_conflict_fetches_existing(mocker: MockerFixture, mock_settings):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|x", "name": "Test User", "email": "test@example.com"},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    existing = SimpleNamespace(id="u-existing")
    db = _DB(None)

    def _raise_conflict():
        db.value = existing
        raise IntegrityError("insert", {}, Exception("conflict"))

    db.commit = _raise_conflict
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    assert get_current_user_id(credentials, db, mock_settings) == "u-existing"
    assert db.rolled_back is True


def test_get_current_user_id_fetches_userinfo_when_claims_missing(
    mocker: MockerFixture, mock_settings
):
    USERINFO_CACHE.clear()
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|x", "exp": 4102444800},
    )
    fetch_userinfo_mock = mocker.patch(
        "app.routes.dependencies.fetch_userinfo_claims",
        return_value={"name": "From UserInfo", "email": "userinfo@example.com"},
    )
    db = _DB(None)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    _ = get_current_user_id(credentials, db, mock_settings)
    _ = get_current_user_id(credentials, db, mock_settings)
    created_user = db.added[0]
    assert created_user.name == "From UserInfo"
    assert created_user.email == "userinfo@example.com"
    assert fetch_userinfo_mock.call_count == 1


def test_get_current_user_id_real_db_creates_user(test_db, mocker: MockerFixture, mock_settings):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|db-create", "name": "DB User", "email": "Db@Example.com"},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    created_user_id = get_current_user_id(credentials, test_db, mock_settings)

    created_user = test_db.get(AppUser, created_user_id)
    assert created_user is not None
    assert created_user.auth0_user_id == "auth0|db-create"
    assert created_user.name == "DB User"
    assert created_user.email == "db@example.com"


def test_get_current_user_id_real_db_returns_existing_user(
    test_db, mocker: MockerFixture, mock_settings
):
    existing_id = uuid4()
    existing_user = AppUser(
        id=existing_id,
        auth0_user_id="auth0|db-existing",
        name="Existing User",
        email="existing@example.com",
    )
    test_db.add(existing_user)
    test_db.commit()

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|db-existing"},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    user_id = get_current_user_id(credentials, test_db, mock_settings)

    assert user_id == existing_id
    assert test_db.query(AppUser).filter(AppUser.auth0_user_id == "auth0|db-existing").count() == 1


def test_get_current_user_id_real_db_updates_placeholder_profile(
    test_db, mocker: MockerFixture, mock_settings
):
    existing_id = uuid4()
    existing_user = AppUser(
        id=existing_id,
        auth0_user_id="auth0|db-placeholder",
        name="auth0|db-placeholder",
        email="auth0_db-placeholder@unknown.local",
    )
    test_db.add(existing_user)
    test_db.commit()

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={
            "sub": "auth0|db-placeholder",
            "name": "Updated Name",
            "email": "updated@example.com",
        },
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    user_id = get_current_user_id(credentials, test_db, mock_settings)

    refreshed = test_db.get(AppUser, user_id)
    assert refreshed is not None
    assert refreshed.name == "Updated Name"
    assert refreshed.email == "updated@example.com"


def test_get_current_user_id_grants_sbp_bundle_credit_on_role_approval(
    test_db, mocker: MockerFixture, mock_settings
):
    existing_id = uuid4()
    existing_user = AppUser(
        id=existing_id,
        auth0_user_id="auth0|approved",
        name="Approved User",
        email="approved@example.com",
    )
    test_db.add(existing_user)
    test_db.commit()

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={
            "sub": "auth0|approved",
            "https://biocommons.org.au/roles": ["biocommons/group/sbp_workflow_execution"],
        },
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    user_id = get_current_user_id(credentials, test_db, mock_settings)

    granted_user = test_db.get(AppUser, user_id)
    assert granted_user.credit == 1000
    assert granted_user.credit_updated_by == "sbp bundle approval"
    assert granted_user.sbp_bundle_credit_granted_at is not None


def test_get_current_user_id_does_not_grant_sbp_bundle_credit_twice(
    test_db, mocker: MockerFixture, mock_settings
):
    existing_id = uuid4()
    existing_user = AppUser(
        id=existing_id,
        auth0_user_id="auth0|already-granted",
        name="Already Granted",
        email="already-granted@example.com",
        credit=1000,
    )
    test_db.add(existing_user)
    test_db.commit()
    test_db.refresh(existing_user)
    first_grant_timestamp = existing_user.sbp_bundle_credit_granted_at
    assert first_grant_timestamp is None

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={
            "sub": "auth0|already-granted",
            "https://biocommons.org.au/roles": ["biocommons/group/sbp_workflow_execution"],
        },
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    user_id = get_current_user_id(credentials, test_db, mock_settings)
    get_current_user_id(credentials, test_db, mock_settings)

    granted_user = test_db.get(AppUser, user_id)
    assert granted_user.credit == 2000  # granted once, on top of the pre-existing 1000
    assert granted_user.sbp_bundle_credit_granted_at is not None


def test_get_current_user_id_no_grant_without_role(test_db, mocker: MockerFixture, mock_settings):
    existing_id = uuid4()
    existing_user = AppUser(
        id=existing_id,
        auth0_user_id="auth0|no-role",
        name="No Role",
        email="no-role@example.com",
    )
    test_db.add(existing_user)
    test_db.commit()

    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "auth0|no-role", "https://biocommons.org.au/roles": []},
    )
    mocker.patch("app.routes.dependencies.fetch_userinfo_claims", return_value={})
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")

    user_id = get_current_user_id(credentials, test_db, mock_settings)

    unchanged_user = test_db.get(AppUser, user_id)
    assert unchanged_user.credit == 0
    assert unchanged_user.sbp_bundle_credit_granted_at is None


def test_require_agent_health_permission_allows_when_present(mocker: MockerFixture, mock_settings):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "m2m-client@clients", "permissions": ["read:agent-health"]},
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    assert require_agent_health_permission(credentials, mock_settings) is None


def test_require_agent_health_permission_rejects_missing_permission(
    mocker: MockerFixture, mock_settings
):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "m2m-client@clients", "permissions": ["read:something-else"]},
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    with pytest.raises(HTTPException) as exc:
        require_agent_health_permission(credentials, mock_settings)
    assert exc.value.status_code == 403


def test_require_agent_health_permission_rejects_non_list_claim(
    mocker: MockerFixture, mock_settings
):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "m2m-client@clients", "permissions": "read:agent-health"},
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    with pytest.raises(HTTPException) as exc:
        require_agent_health_permission(credentials, mock_settings)
    assert exc.value.status_code == 403


def test_require_agent_health_permission_rejects_missing_claim(
    mocker: MockerFixture, mock_settings
):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        return_value={"sub": "m2m-client@clients"},
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="mock-token")
    with pytest.raises(HTTPException) as exc:
        require_agent_health_permission(credentials, mock_settings)
    assert exc.value.status_code == 403


def test_require_agent_health_permission_invalid_token_raises_401(
    mocker: MockerFixture, mock_settings
):
    mocker.patch(
        "app.routes.dependencies.verify_access_token_claims",
        side_effect=HTTPException(status_code=401, detail="Invalid token"),
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials="bad-token")
    with pytest.raises(HTTPException) as exc:
        require_agent_health_permission(credentials, mock_settings)
    assert exc.value.status_code == 401
