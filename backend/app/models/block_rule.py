"""Active Defense perimeter IP blocklist ORM model."""

import uuid
from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Integer, String
from sqlalchemy.types import Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class BlockRule(Base):
    """Persisted perimeter IP containment rule enforced by Active Defense."""

    __tablename__ = "block_rules"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    ip: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    reason: Mapped[str] = mapped_column(String(500), default="Manual SOC containment", nullable=False)
    severity: Mapped[str] = mapped_column(String(32), default="critical", nullable=False)
    blocked_by: Mapped[str] = mapped_column(String(255), default="system", nullable=False)
    hits_blocked: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    blocked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
