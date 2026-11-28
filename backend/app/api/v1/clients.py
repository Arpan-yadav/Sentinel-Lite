"""Client / Organization Management API routes with live CIDR telemetry correlation."""

import ipaddress
import uuid
from typing import Any, List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, require_admin
from app.models.alert import Alert
from app.models.client import Client
from app.models.incident import Incident, IncidentStatus
from app.models.incident_event import IncidentEvent
from app.models.security_event import SecurityEvent
from app.models.user import User
from app.schemas.client import ClientCreate, ClientResponse, ClientUpdate

router = APIRouter(prefix="/v1/clients", tags=["Clients"])

# Primary monitored subnet mapped to SentinelLite's actual default target gateway (10.0.0.0/24),
# plus sample multi-tenant enterprise CIDRs whose counts/health compute live from DB telemetry.
DEFAULT_CLIENTS = [
    {
        "name": "SentinelLite Primary SOC Subnet",
        "industry": "Internal Core Infrastructure",
        "tier": "Enterprise",
        "status": "active",
        "network_cidr": "10.0.0.0/24",
        "contact_email": "admin@sentinellite.io",
        "health_score": 100,
        "active_incidents": 0,
    },
    {
        "name": "FinCorp Global Banking (Demo Tenant)",
        "industry": "Financial Services",
        "tier": "Enterprise",
        "status": "active",
        "network_cidr": "10.100.0.0/16",
        "contact_email": "security@fincorp.io",
        "health_score": 100,
        "active_incidents": 0,
    },
    {
        "name": "HealthSecure Cloud (Demo Tenant)",
        "industry": "Healthcare & Biotech",
        "tier": "Enterprise",
        "status": "active",
        "network_cidr": "172.16.0.0/16",
        "contact_email": "hipaa-sec@healthsecure.org",
        "health_score": 100,
        "active_incidents": 0,
    },
    {
        "name": "Nexus Aerospace & Defense (Demo Tenant)",
        "industry": "Defense & Logistics",
        "tier": "Enterprise",
        "status": "active",
        "network_cidr": "192.168.10.0/24",
        "contact_email": "ciso@nexusaero.com",
        "health_score": 100,
        "active_incidents": 0,
    },
]


async def _seed_default_clients(db: AsyncSession) -> None:
    """Seed initial client tenants if database table is empty."""
    try:
        stmt = select(Client)
        res = await db.execute(stmt)
        existing = res.scalars().all()
        if not existing:
            for c_data in DEFAULT_CLIENTS:
                db.add(Client(**c_data))
            await db.commit()
    except Exception:
        await db.rollback()


def _ip_in_cidr(ip_str: str, network: ipaddress.IPv4Network | ipaddress.IPv6Network) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str.strip())
        return addr in network
    except Exception:
        return False


async def _enrich_clients_with_live_metrics(db: AsyncSession, clients: List[Client]) -> List[Client]:
    """Compute real-time active_incidents, status, and health_score for each client
    by correlating its monitored CIDR subnet against actual DB incidents and alerts."""
    if not clients:
        return clients

    # Fetch open incidents and their linked alert target/source IPs
    stmt = (
        select(
            Incident.id,
            Incident.severity,
            Incident.status,
            SecurityEvent.source_ip,
            SecurityEvent.dest_ip,
        )
        .join(IncidentEvent, IncidentEvent.incident_id == Incident.id)
        .join(Alert, Alert.id == IncidentEvent.alert_id)
        .join(SecurityEvent, SecurityEvent.id == Alert.event_id)
        .where(Incident.status.in_([IncidentStatus.new, IncidentStatus.investigating]))
    )
    rows = (await db.execute(stmt)).all()

    for client in clients:
        try:
            net = ipaddress.ip_network(client.network_cidr, strict=False)
        except Exception:
            client.active_incidents = 0
            client.health_score = 100
            client.status = "active"
            continue

        matched_incidents: dict[uuid.UUID, str] = {}
        for inc_id, sev, _st, src_ip, dst_ip in rows:
            if (dst_ip and _ip_in_cidr(dst_ip, net)) or (src_ip and _ip_in_cidr(src_ip, net)):
                sev_val = sev.value if hasattr(sev, "value") else str(sev)
                matched_incidents[inc_id] = sev_val

        count = len(matched_incidents)
        penalty = 0
        for sev_val in matched_incidents.values():
            if sev_val == "critical":
                penalty += 15
            elif sev_val == "high":
                penalty += 8
            elif sev_val == "medium":
                penalty += 4
            else:
                penalty += 2

        computed_health = max(5, min(100, 100 - penalty))
        client.active_incidents = count
        client.health_score = computed_health
        if computed_health < 50:
            client.status = "critical"
        elif count > 0 or computed_health < 85:
            client.status = "warning"
        else:
            client.status = "active"

    return clients


@router.get("", response_model=List[ClientResponse])
async def list_clients(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """List all monitored client tenants with dynamically calculated DB incident & health metrics."""
    await _seed_default_clients(db)
    stmt = select(Client).order_by(desc(Client.created_at))
    result = await db.execute(stmt)
    clients = list(result.scalars().all())
    return await _enrich_clients_with_live_metrics(db, clients)


@router.post("", response_model=ClientResponse, status_code=status.HTTP_201_CREATED)
async def create_client(
    client_in: ClientCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> Any:
    """Register a new enterprise client tenant (Admin only)."""
    stmt = select(Client).where(Client.name == client_in.name)
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A client organization with this name already exists",
        )

    client = Client(**client_in.model_dump())
    db.add(client)
    await db.commit()
    await db.refresh(client)
    enriched = await _enrich_clients_with_live_metrics(db, [client])
    return enriched[0]


@router.get("/{id}", response_model=ClientResponse)
async def get_client(
    id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Get single client details with live CIDR metrics."""
    stmt = select(Client).where(Client.id == id)
    client = (await db.execute(stmt)).scalar_one_or_none()
    if not client:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Client not found",
        )
    enriched = await _enrich_clients_with_live_metrics(db, [client])
    return enriched[0]


@router.put("/{id}", response_model=ClientResponse)
async def update_client(
    id: uuid.UUID,
    client_in: ClientUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> Any:
    """Update enterprise client status or details (Admin only)."""
    stmt = select(Client).where(Client.id == id)
    client = (await db.execute(stmt)).scalar_one_or_none()
    if not client:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Client not found",
        )

    for field, val in client_in.model_dump(exclude_unset=True).items():
        setattr(client, field, val)

    await db.commit()
    await db.refresh(client)
    enriched = await _enrich_clients_with_live_metrics(db, [client])
    return enriched[0]


@router.delete("/{id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_client(
    id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
) -> None:
    """Remove a client organization (Admin only)."""
    stmt = select(Client).where(Client.id == id)
    client = (await db.execute(stmt)).scalar_one_or_none()
    if not client:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Client not found",
        )
    await db.delete(client)
    await db.commit()
