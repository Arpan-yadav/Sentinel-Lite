"""Pydantic schemas for security events."""

from datetime import datetime, timezone
from uuid import UUID

from pydantic import BaseModel, Field


class SecurityEventCreate(BaseModel):
    """Schema for creating a security event (supports minimal payloads from external SDKs)."""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    source_ip: str
    dest_ip: str = "0.0.0.0"
    source_port: int = 0
    dest_port: int = 80
    protocol: str = "TCP"
    event_type: str
    raw_data: dict | None = None
    asset_id: UUID | None = None


class SecurityEventResponse(BaseModel):
    """Schema for security event in API responses."""
    id: UUID
    timestamp: datetime
    source_ip: str
    dest_ip: str
    source_port: int
    dest_port: int
    protocol: str
    event_type: str
    raw_data: dict | None = None
    asset_id: UUID | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class SecurityEventFilter(BaseModel):
    """Filter / pagination params for listing security events."""
    source_ip: str | None = None
    dest_ip: str | None = None
    event_type: str | None = None
    protocol: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    page: int = 1
    page_size: int = 50

    @property
    def per_page(self) -> int:
        return self.page_size


class BatchDeleteEventsRequest(BaseModel):
    """Schema for batch deleting events."""
    event_ids: list[UUID]
