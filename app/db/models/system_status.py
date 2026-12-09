"""Database-backed cache and history for runtime system health."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, Text, update
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from ...schemas.health import SystemStatus
from .. import Base

if TYPE_CHECKING:
    from .backends import ComputeBackend


class SystemStatusCache(Base):
    """
    Stores current system health status in the DB, so it can be shared across
    processes. Keys identify the monitored scope: ``shared:seqera_api`` or
    ``backend:<uuid>``. System-wide status is derived from these scoped rows;
    legacy ``system_status`` rows are no longer read by health collection.
    """

    __tablename__ = "system_status_cache"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    @staticmethod
    def key_for_backend(backend_id: UUID | None = None) -> str:
        return f"backend:{backend_id}" if backend_id is not None else "shared:seqera_api"

    def is_fresh(self, now: datetime) -> bool:
        expires_at = self.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now < expires_at

    def get_status(self) -> SystemStatus:
        """
        Return a SystemStatus object from the cache payload.
        """
        return SystemStatus.model_validate(self.payload)


class SystemStatusIncident(Base):
    """
    One row per downtime period for a monitored component: opened when a probe
    first reports ``degraded``/``unhealthy``, closed when it next reports
    ``healthy`` or monitoring stops because its backend is disabled.
    Healthy checks are never recorded, so storage scales with the
    number of actual outages rather than with polling frequency.

    backend_id is null for shared components
    """

    __tablename__ = "system_status_incidents"
    __table_args__ = (
        Index("ix_system_status_incidents_component_started_at", "component", "started_at"),
        Index(
            "ix_system_status_incidents_backend_component_started_at",
            "backend_id",
            "component",
            "started_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    backend_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("compute_backend.id", ondelete="RESTRICT"), nullable=True
    )
    backend: Mapped[ComputeBackend | None] = relationship()
    component: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)

    @classmethod
    def close_for_disabled_backends(cls, session: Session, *, ended_at: datetime) -> None:
        """End open backend incidents without changing their severity or diagnostics."""
        session.execute(
            update(cls)
            .where(cls.ended_at.is_(None), cls.backend.has(enabled=False))
            .values(ended_at=ended_at)
        )
