"""
Active Defense & Autonomous Mitigation API routes.
Provides DB-persisted dynamic IP blocklists, one-click incident containment,
live middleware enforcement verification, and defense playbooks.
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Set
import uuid
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session, get_db
from app.core.security import create_access_token, get_current_user
from app.models.block_rule import BlockRule
from app.models.incident import IncidentStatus
from app.models.user import User
from app.schemas.incident import IncidentUpdate
from app.services.incident_service import IncidentService

router = APIRouter(prefix="/v1/defense", tags=["Active Defense"])

# Fast in-memory set kept strictly synchronized with PostgreSQL/SQLite `block_rules` table
ACTIVE_BLOCKED_IPS: Set[str] = set()


async def sync_blocklist_cache_from_db() -> None:
    """Refresh the fast in-memory blocked IP set from database on startup or mutation."""
    try:
        now = datetime.now(timezone.utc)
        async with async_session() as db:
            res = await db.execute(select(BlockRule).where(BlockRule.is_active == True))  # noqa: E712
            rules = res.scalars().all()
            ACTIVE_BLOCKED_IPS.clear()
            for r in rules:
                exp = r.expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp > now:
                    ACTIVE_BLOCKED_IPS.add(r.ip)
    except Exception:
        pass


async def record_blocked_hit(ip: str) -> None:
    """Increment real hits_blocked counter in DB when perimeter middleware drops traffic."""
    try:
        async with async_session() as db:
            await db.execute(
                update(BlockRule)
                .where(BlockRule.ip == ip, BlockRule.is_active == True)  # noqa: E712
                .values(hits_blocked=BlockRule.hits_blocked + 1)
            )
            await db.commit()
    except Exception:
        pass


def _serialize_rule(rule: BlockRule) -> Dict[str, Any]:
    return {
        "id": str(rule.id),
        "ip": rule.ip,
        "reason": rule.reason,
        "severity": rule.severity,
        "blocked_by": rule.blocked_by,
        "hits_blocked": rule.hits_blocked,
        "is_active": rule.is_active,
        "blocked_at": rule.blocked_at.isoformat() if rule.blocked_at else None,
        "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
    }


class BlockRequest(BaseModel):
    ip: str = Field(..., description="IPv4 or IPv6 address to block")
    reason: str = Field("Manual SOC block rule", description="Justification for containment")
    severity: str = Field("critical", description="Threat severity level")
    duration_hours: int = Field(168, ge=1, le=8760, description="Block rule TTL in hours (default 7 days)")


class TestEnforcementRequest(BaseModel):
    ip: str = Field(..., description="IP address to test against live Active Defense perimeter middleware")


@router.get("/blocklist")
async def get_active_blocklist(
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Return active DB-persisted IP blocklist for external websites, firewalls, and SentinelLite SDKs."""
    now = datetime.now(timezone.utc)
    res = await db.execute(
        select(BlockRule)
        .where(BlockRule.is_active == True)  # noqa: E712
        .order_by(BlockRule.blocked_at.desc())
    )
    all_rules = list(res.scalars().all())
    active_rules = []
    ACTIVE_BLOCKED_IPS.clear()

    for r in all_rules:
        exp = r.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp > now:
            ACTIVE_BLOCKED_IPS.add(r.ip)
            active_rules.append(_serialize_rule(r))

    return {
        "status": "success",
        "total_blocked": len(active_rules),
        "updated_at": now.isoformat(),
        "rules": active_rules,
    }


@router.post("/block", status_code=status.HTTP_201_CREATED)
async def block_ip(
    request: BlockRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Persist an active defense IP block rule in the database and enforce immediately."""
    now = datetime.now(timezone.utc)
    ip = request.ip.strip()
    expires_at = now + timedelta(hours=request.duration_hours)

    existing = (await db.execute(select(BlockRule).where(BlockRule.ip == ip))).scalar_one_or_none()
    if existing:
        existing.reason = request.reason
        existing.severity = request.severity
        existing.blocked_by = current_user.email
        existing.is_active = True
        existing.blocked_at = now
        existing.expires_at = expires_at
        rule = existing
    else:
        rule = BlockRule(
            ip=ip,
            reason=request.reason,
            severity=request.severity,
            blocked_by=current_user.email,
            hits_blocked=0,
            is_active=True,
            blocked_at=now,
            expires_at=expires_at,
        )
        db.add(rule)

    await db.commit()
    await db.refresh(rule)
    ACTIVE_BLOCKED_IPS.add(ip)

    return {
        "status": "success",
        "message": f"IP {ip} persisted in Active Defense DB & enforced on perimeter boundary.",
        "rule": _serialize_rule(rule),
    }


@router.delete("/unblock/{ip}")
async def unblock_ip(
    ip: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Revoke and deactivate an IP block rule from the database and live middleware."""
    clean_ip = ip.strip()
    rule = (
        await db.execute(
            select(BlockRule).where(BlockRule.ip == clean_ip, BlockRule.is_active == True)  # noqa: E712
        )
    ).scalar_one_or_none()

    if not rule:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="IP not found in active blocklist")

    rule.is_active = False
    await db.commit()
    ACTIVE_BLOCKED_IPS.discard(clean_ip)
    return {"status": "success", "message": f"IP {clean_ip} removed from active blocklist."}


@router.post("/contain-incident/{incident_id}")
async def contain_incident(
    incident_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Execute one-click chokepoint containment for all external source IPs in an incident."""
    incident = await IncidentService.get_incident(db, incident_id)
    if not incident:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Incident not found")

    timeline_events = await IncidentService.get_incident_timeline(db, incident_id)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=168)
    blocked_ips: List[str] = []

    seen_ips: Set[str] = set()
    for ev in timeline_events:
        src_ip = (ev.get("source_ip") or "").strip()
        if (
            src_ip
            and src_ip not in seen_ips
            and not src_ip.startswith("192.168.")
            and not src_ip.startswith("10.")
            and not src_ip.startswith("127.")
        ):
            seen_ips.add(src_ip)
            existing = (await db.execute(select(BlockRule).where(BlockRule.ip == src_ip))).scalar_one_or_none()
            sev_str = incident.severity.value if hasattr(incident.severity, "value") else str(incident.severity)
            if existing:
                if not existing.is_active:
                    existing.is_active = True
                    existing.reason = f"Automated TKG Chokepoint Containment: {incident.title}"
                    existing.severity = sev_str
                    existing.blocked_by = current_user.email
                    existing.blocked_at = now
                    existing.expires_at = expires_at
                    blocked_ips.append(src_ip)
            else:
                db.add(
                    BlockRule(
                        ip=src_ip,
                        reason=f"Automated TKG Chokepoint Containment: {incident.title}",
                        severity=sev_str,
                        blocked_by=current_user.email,
                        hits_blocked=0,
                        is_active=True,
                        blocked_at=now,
                        expires_at=expires_at,
                    )
                )
                blocked_ips.append(src_ip)
            ACTIVE_BLOCKED_IPS.add(src_ip)

    await IncidentService.update_incident(
        db, incident_id, IncidentUpdate(status=IncidentStatus.investigating)
    )
    await db.commit()

    msg = (
        f"Contained {len(blocked_ips)} malicious attacker vector(s) ({', '.join(blocked_ips)}) on perimeter boundary."
        if blocked_ips
        else f"Attacker vector(s) ({', '.join(sorted(seen_ips)) or 'none'}) already contained on perimeter boundary; incident set to INVESTIGATING."
    )

    return {
        "status": "success",
        "incident_id": str(incident_id),
        "contained_ips": blocked_ips,
        "active_ips": sorted(seen_ips),
        "message": msg,
    }


@router.post("/test-enforcement")
async def test_block_enforcement(
    payload: TestEnforcementRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
) -> Any:
    """Dispatch a real HTTP request through SentinelLite's ASGI middleware stack as `payload.ip`.

    Proves whether Active Defense actually intercepts & drops traffic (HTTP 403)
    and increments `hits_blocked` in the database.
    """
    import httpx

    test_ip = payload.ip.strip()
    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://perimeter-probe") as client:
        resp = await client.get(
            "/api/v1/events/?page=1&page_size=1",
            headers={
                "X-Sentinel-Probe-IP": test_ip,
                "Authorization": request.headers.get("Authorization", ""),
            },
        )

    return {
        "tested_ip": test_ip,
        "http_status": resp.status_code,
        "blocked": resp.status_code == 403,
        "response_body": resp.json() if "application/json" in resp.headers.get("content-type", "") else resp.text,
        "message": (
            f"ENFORCED: Middleware intercepted & dropped request from {test_ip} with HTTP 403 Forbidden."
            if resp.status_code == 403
            else f"ALLOWED: {test_ip} is NOT blocked (middleware passed request -> HTTP {resp.status_code})."
        ),
    }


@router.get("/sensor-token")
async def generate_sensor_token(
    days: int = 90,
    current_user: User = Depends(get_current_user),
) -> Any:
    """Issue a signed long-lived JWT sensor token for external website SDKs (Python/Node)."""
    clamped_days = max(1, min(days, 365))
    role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    token = create_access_token(
        data={
            "sub": str(current_user.id),
            "email": current_user.email,
            "role": role_val,
            "scope": "sensor",
        },
        expires_delta=timedelta(days=clamped_days),
    )
    return {
        "sensor_token": token,
        "expires_in_days": clamped_days,
        "header": f"Authorization: Bearer {token}",
    }
