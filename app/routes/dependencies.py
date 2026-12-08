"""Shared FastAPI dependencies for route modules."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from typing import cast
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..auth.validator import fetch_userinfo_claims, verify_access_token_claims
from ..config import Settings, get_settings
from ..db import SessionLocal
from ..db.models.core import AppUser
from ..services.credits import SBP_BUNDLE_CREDIT_ACTOR, SBP_USER_CREDIT_ALLOWANCE

security = HTTPBearer()
USERINFO_CACHE: dict[str, tuple[float, dict[str, object]]] = {}


def _get_token_expiry_epoch(claims: dict[str, object]) -> float | None:
    raw_exp = claims.get("exp")
    if isinstance(raw_exp, (int, float)):
        return float(raw_exp)
    return None


def _fetch_userinfo_claims_cached(token: str, claims: dict[str, object]) -> dict[str, object]:
    now = time()
    cached = USERINFO_CACHE.get(token)
    if cached and cached[0] > now:
        return cached[1]

    userinfo = fetch_userinfo_claims(token)
    if not userinfo:
        return {}

    expiry_epoch = _get_token_expiry_epoch(claims)
    if expiry_epoch is not None and expiry_epoch > now:
        USERINFO_CACHE[token] = (expiry_epoch, userinfo)
    return userinfo


def _extract_name_email_from_claims(
    auth0_user_id: str,
    claims: dict[str, object],
    token: str,
) -> tuple[str, str]:
    name_claim = claims.get("name") or claims.get("nickname")
    email_claim = claims.get("email")

    if not (isinstance(name_claim, str) and name_claim.strip()) or not (
        isinstance(email_claim, str) and email_claim.strip()
    ):
        userinfo = _fetch_userinfo_claims_cached(token, claims)
        if not (isinstance(name_claim, str) and name_claim.strip()):
            name_claim = userinfo.get("name") or userinfo.get("nickname")
        if not (isinstance(email_claim, str) and email_claim.strip()):
            email_claim = userinfo.get("email")

    name = (
        str(name_claim).strip()
        if isinstance(name_claim, str) and name_claim.strip()
        else auth0_user_id
    )
    if isinstance(email_claim, str) and email_claim.strip():
        email = email_claim.strip().lower()
    else:
        safe_sub = auth0_user_id.replace("|", "_")
        email = f"{safe_sub}@unknown.local"

    return name, email


def get_client_ip(request: Request) -> str | None:
    forwarded_for = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return forwarded_for or (request.client.host if request.client else None)


def get_db() -> Generator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_temp_file_path() -> Generator[Path]:
    """Keep a temporary file available until the request scope exits."""
    with NamedTemporaryFile(delete=False) as temp_file:
        path = Path(temp_file.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def get_current_user_id(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UUID:
    # HTTPBearer automatically extracts the token from "Bearer <token>"
    token = credentials.credentials

    claims = verify_access_token_claims(token, settings=settings)
    auth0_user_id = cast(str, claims["sub"])
    user = db.execute(
        select(AppUser).where(AppUser.auth0_user_id == auth0_user_id)
    ).scalar_one_or_none()

    name, email = _extract_name_email_from_claims(auth0_user_id, claims, token)

    if not user:
        user = AppUser(
            id=uuid4(),
            auth0_user_id=auth0_user_id,
            name=name,
            email=email,
        )
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            # Handle race where another request inserts the same auth0_user_id concurrently.
            db.rollback()
            existing = db.execute(
                select(AppUser).where(AppUser.auth0_user_id == auth0_user_id)
            ).scalar_one_or_none()
            if existing is None:
                raise
            user = existing
    else:
        # Refresh profile fields when we have better info than the placeholder values.
        should_update = False
        if user.name == auth0_user_id and name != auth0_user_id:
            user.name = name
            should_update = True
        if user.email.endswith("@unknown.local") and not email.endswith("@unknown.local"):
            user.email = email
            should_update = True
        if should_update:
            db.commit()

    _grant_sbp_bundle_credit_if_approved(user, claims, db, settings)

    return cast(UUID, user.id)


def _has_workflow_execution_role(claims: dict[str, object], settings: Settings) -> bool:
    required_role = settings.auth.workflow_execution_role
    roles = claims.get(settings.admin.roles_claim, [])
    return bool(required_role) and isinstance(roles, list) and required_role in roles


def _grant_sbp_bundle_credit_if_approved(
    user: AppUser, claims: dict[str, object], db: Session, settings: Settings
) -> None:
    """Grant the one-time SBP bundle credit the first time this user's token
    carries the workflow execution role. The ``WHERE ... IS NULL`` guard and
    DB-side ``credit + SBP_USER_CREDIT_ALLOWANCE`` increment make the grant
    atomic, so concurrent requests for the same user can't both pass the check
    and double-grant. The monthly refresh job (``refresh_user_credits``) only
    ever touches users who already have this flag set, so it can't race with
    a role approval landing between refreshes."""
    if not _has_workflow_execution_role(claims, settings):
        return

    now = datetime.now(UTC)
    db.execute(
        update(AppUser)
        .where(AppUser.id == user.id, AppUser.sbp_bundle_credit_granted_at.is_(None))
        .values(
            credit=AppUser.credit + SBP_USER_CREDIT_ALLOWANCE,
            credit_updated_at=now,
            credit_updated_by=SBP_BUNDLE_CREDIT_ACTOR,
            sbp_bundle_credit_granted_at=now,
        )
    )
    db.commit()


def require_workflow_execution_role(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    settings: Settings = Depends(get_settings),
) -> None:
    """Raise HTTP 403 if the token does not carry the workflow execution role."""
    claims = verify_access_token_claims(credentials.credentials, settings=settings)
    if not _has_workflow_execution_role(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workflow execution role required.",
        )


AGENT_HEALTH_PERMISSION = "read:agent-health"


def require_agent_health_permission(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    settings: Settings = Depends(get_settings),
) -> None:
    """Raise HTTP 403 if the token does not carry the agent-health permission."""
    claims = verify_access_token_claims(credentials.credentials, settings=settings)

    permissions = claims.get("permissions", [])
    if not isinstance(permissions, list) or AGENT_HEALTH_PERMISSION not in permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent health permission required.",
        )
