"""
Remote Log Source Connector — pull security logs from any external server or API.

Supports:
  - JSON array endpoints (REST APIs returning [{...}, ...])
  - NDJSON / newline-delimited JSON (one JSON object per line)
  - CSV endpoints
  - Bearer token, API-Key header, or no-auth
  - Preview mode (fetch & analyse without persisting) + ingest mode
  - Configurable field-mapping so logs from any schema work
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.user import User

router = APIRouter(prefix="/v1/remote-sources", tags=["Remote Log Sources"])


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class RemoteSourceRequest(BaseModel):
    """Specification for fetching logs from an external server."""

    url: str = Field(..., description="Full URL of the remote log endpoint")
    auth_type: str = Field(
        "none",
        description="Auth type: 'none' | 'bearer' | 'api_key' | 'basic'",
    )
    auth_token: Optional[str] = Field(None, description="Bearer token or API key value")
    auth_header: Optional[str] = Field(
        "Authorization",
        description="Header name for auth (e.g. 'Authorization', 'X-API-Key')",
    )
    basic_username: Optional[str] = Field(None, description="Username for basic auth")
    basic_password: Optional[str] = Field(None, description="Password for basic auth")

    response_format: str = Field(
        "auto",
        description="Response format: 'auto' | 'json' | 'ndjson' | 'csv'",
    )

    # Field-mapping overrides so the user can point to their own column names
    field_map: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Map SentinelLite field → remote field name. "
            "Keys: timestamp, source_ip, dest_ip, source_port, dest_port, protocol, event_type, label"
        ),
        example={
            "source_ip": "client_ip",
            "event_type": "log_level",
            "timestamp": "created_at",
        },
    )

    # JSON-only: dot-path to the records array inside the response object
    records_path: Optional[str] = Field(
        None,
        description=(
            "Dot-path to the list of records inside the JSON response body. "
            "E.g. 'data.logs' means response['data']['logs']. "
            "Leave empty if the top-level response IS the array."
        ),
    )

    max_records: int = Field(
        5000,
        ge=1,
        le=50000,
        description="Maximum number of log records to fetch and process",
    )
    timeout_seconds: int = Field(30, ge=5, le=120)
    preview_only: bool = Field(
        False,
        description="If True, fetch and analyse records but do NOT persist them to the database",
    )
    ingest_into_db: bool = Field(
        False,
        description="If True (and preview_only=False), persist fetched events to the live SOC database",
    )
    source_label: str = Field(
        "external-server",
        description="Human-readable label for this remote source (used as event tag)",
    )


class RemoteSourceTestRequest(BaseModel):
    """Lightweight connection-test – just verify the endpoint is reachable."""
    url: str
    auth_type: str = "none"
    auth_token: Optional[str] = None
    auth_header: Optional[str] = "Authorization"
    basic_username: Optional[str] = None
    basic_password: Optional[str] = None
    timeout_seconds: int = 15


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SENTINEL_FIELDS = [
    "timestamp", "source_ip", "dest_ip", "source_port",
    "dest_port", "protocol", "event_type", "label",
]

# Common aliases used by other frameworks → SentinelLite canonical name
_DEFAULT_ALIASES: Dict[str, List[str]] = {
    "timestamp": [
        "timestamp", "time", "created_at", "datetime", "event_time",
        "log_time", "@timestamp", "ts", "date",
    ],
    "source_ip": [
        "source_ip", "src_ip", "client_ip", "remote_addr", "ip",
        "sourceip", "src", "attacker_ip", "originator",
    ],
    "dest_ip": [
        "dest_ip", "dst_ip", "target_ip", "server_ip", "destination_ip",
        "destip", "host", "destination",
    ],
    "source_port": [
        "source_port", "src_port", "sport", "client_port", "sourceport",
    ],
    "dest_port": [
        "dest_port", "dst_port", "dport", "port", "target_port", "destport",
    ],
    "protocol": [
        "protocol", "proto", "transport", "layer4_proto",
    ],
    "event_type": [
        "event_type", "attack_type", "log_level", "category", "type",
        "event", "action", "classification", "threat_type", "severity_name",
    ],
    "label": [
        "label", "class", "attack_category", "is_attack", "target",
        "ground_truth", "malicious",
    ],
}


def _resolve_field(norm_row: Dict[str, str], sentinel_key: str, field_map: Dict[str, str]) -> Optional[str]:
    """Return value for a SentinelLite field, trying user map first then auto-aliases."""
    # User-supplied mapping wins
    if sentinel_key in field_map:
        return norm_row.get(field_map[sentinel_key].lower().strip())
    # Try auto-aliases
    for alias in _DEFAULT_ALIASES.get(sentinel_key, []):
        v = norm_row.get(alias)
        if v is not None:
            return v
    return None


def _build_headers(req: RemoteSourceRequest) -> Dict[str, str]:
    """Construct HTTP request headers from auth config."""
    headers: Dict[str, str] = {
        "Accept": "application/json, text/csv, text/plain, */*",
        "User-Agent": "SentinelLite-AI-SOC/1.0 (+https://sentinellite.io)",
    }
    if req.auth_type == "bearer" and req.auth_token:
        headers[req.auth_header or "Authorization"] = f"Bearer {req.auth_token}"
    elif req.auth_type == "api_key" and req.auth_token:
        headers[req.auth_header or "X-API-Key"] = req.auth_token
    return headers


def _get_auth(req: RemoteSourceRequest):
    """Return httpx auth tuple for basic auth."""
    if req.auth_type == "basic" and req.basic_username:
        return (req.basic_username or "", req.basic_password or "")
    return None


def _extract_records(raw_body: bytes, content_type: str, req: RemoteSourceRequest) -> List[Dict[str, Any]]:
    """Parse the remote response body into a list of dicts."""
    fmt = req.response_format.lower()

    # ---- Auto-detect ----
    if fmt == "auto":
        ct = content_type.lower()
        if "csv" in ct or "text/plain" in ct:
            fmt = "csv"
        elif "ndjson" in ct or "jsonlines" in ct or "json-seq" in ct:
            fmt = "ndjson"
        else:
            # Try JSON first, fall back to NDJSON then CSV
            fmt = "json"

    text = raw_body.decode("utf-8", errors="replace").strip()

    if fmt == "ndjson":
        records = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except Exception:
                    pass
        return records

    if fmt == "csv":
        reader = csv.DictReader(io.StringIO(text))
        return [dict(row) for row in reader]

    # JSON (default)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        # Last resort: try NDJSON
        records = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except Exception:
                    pass
        return records

    # Navigate dot-path to find the list
    if req.records_path:
        for key in req.records_path.split("."):
            if isinstance(parsed, dict):
                parsed = parsed.get(key, [])
            else:
                break

    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        # Try common wrapper keys
        for key in ["data", "logs", "records", "events", "results", "items", "entries"]:
            if key in parsed and isinstance(parsed[key], list):
                return parsed[key]
        # Wrap single object in list
        return [parsed]
    return []


def _map_record_to_event(
    row: Dict[str, Any],
    field_map: Dict[str, str],
    source_label: str,
    index: int,
) -> Optional[Dict[str, Any]]:
    """Convert a raw remote record to a SentinelLite event dict."""
    try:
        norm = {str(k).strip().lower(): str(v).strip() for k, v in row.items() if k is not None}

        src_ip = _resolve_field(norm, "source_ip", field_map) or f"0.0.0.{index % 254 + 1}"
        dst_ip = _resolve_field(norm, "dest_ip", field_map) or "0.0.0.0"

        raw_sport = _resolve_field(norm, "source_port", field_map) or "0"
        raw_dport = _resolve_field(norm, "dest_port", field_map) or "80"
        try:
            sport = int(float(raw_sport))
        except Exception:
            sport = 0
        try:
            dport = int(float(raw_dport))
        except Exception:
            dport = 80

        protocol = (_resolve_field(norm, "protocol", field_map) or "TCP").upper()
        if protocol not in ("TCP", "UDP", "ICMP", "HTTP", "HTTPS", "DNS", "SSH"):
            protocol = "TCP"

        event_type = (
            _resolve_field(norm, "event_type", field_map)
            or _resolve_field(norm, "label", field_map)
            or "remote_log"
        )

        raw_ts = _resolve_field(norm, "timestamp", field_map)
        if raw_ts:
            try:
                ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            except Exception:
                try:
                    # Try epoch seconds
                    ts = datetime.fromtimestamp(float(raw_ts), tz=timezone.utc)
                except Exception:
                    ts = datetime.now(timezone.utc)
        else:
            ts = datetime.now(timezone.utc)

        return {
            "id": uuid.uuid4(),
            "timestamp": ts,
            "source_ip": src_ip,
            "dest_ip": dst_ip,
            "source_port": sport,
            "dest_port": dport,
            "protocol": protocol,
            "event_type": event_type,
            "raw_data": {**row, "_source": source_label},
            "asset_id": None,
            "created_at": datetime.now(timezone.utc),
        }
    except Exception:
        return None


def _build_summary(events: List[Dict[str, Any]], total_raw: int, skipped: int, source_label: str) -> Dict[str, Any]:
    """Build a metadata summary over the mapped event list."""
    type_counts: Dict[str, int] = {}
    proto_counts: Dict[str, int] = {}
    unique_src_ips: set = set()
    unique_dst_ips: set = set()

    for ev in events:
        et = str(ev.get("event_type", "unknown"))
        pr = str(ev.get("protocol", "TCP"))
        type_counts[et] = type_counts.get(et, 0) + 1
        proto_counts[pr] = proto_counts.get(pr, 0) + 1
        unique_src_ips.add(ev.get("source_ip"))
        unique_dst_ips.add(ev.get("dest_ip"))

    top_attack = max(type_counts, key=type_counts.get) if type_counts else "unknown"

    return {
        "source_label": source_label,
        "total_raw_records": total_raw,
        "records_mapped": len(events),
        "records_skipped": skipped,
        "unique_source_ips": len(unique_src_ips),
        "unique_dest_ips": len(unique_dst_ips),
        "event_type_distribution": type_counts,
        "protocol_distribution": proto_counts,
        "top_event_type": top_attack,
    }


def _sample_preview(events: List[Dict[str, Any]], n: int = 20) -> List[Dict[str, Any]]:
    """Return a small human-readable preview of mapped events."""
    out = []
    for ev in events[:n]:
        out.append({
            "timestamp": ev["timestamp"].isoformat() if isinstance(ev["timestamp"], datetime) else str(ev["timestamp"]),
            "source_ip": ev["source_ip"],
            "dest_ip": ev["dest_ip"],
            "source_port": ev["source_port"],
            "dest_port": ev["dest_port"],
            "protocol": ev["protocol"],
            "event_type": ev["event_type"],
        })
    return out


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/test-connection")
async def test_remote_connection(
    req: RemoteSourceTestRequest,
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Verify that SentinelLite can reach the remote endpoint.
    Returns HTTP status, response size, and detected content-type.
    """
    headers: Dict[str, str] = {
        "Accept": "application/json, text/csv, text/plain, */*",
        "User-Agent": "SentinelLite-AI-SOC/1.0",
    }
    if req.auth_type == "bearer" and req.auth_token:
        headers[req.auth_header or "Authorization"] = f"Bearer {req.auth_token}"
    elif req.auth_type == "api_key" and req.auth_token:
        headers[req.auth_header or "X-API-Key"] = req.auth_token

    auth = None
    if req.auth_type == "basic" and req.basic_username:
        auth = (req.basic_username, req.basic_password or "")

    try:
        async with httpx.AsyncClient(timeout=req.timeout_seconds, follow_redirects=True) as client:
            resp = await client.get(req.url, headers=headers, auth=auth)
        body_size = len(resp.content)
        content_type = resp.headers.get("content-type", "unknown")

        # Peek at the first 500 bytes to guess format
        snippet = resp.text[:500] if hasattr(resp, "text") else ""

        return {
            "status": "reachable",
            "http_status_code": resp.status_code,
            "content_type": content_type,
            "response_size_bytes": body_size,
            "preview_snippet": snippet,
            "message": f"Connection successful — HTTP {resp.status_code}. Response size: {body_size} bytes.",
        }
    except httpx.ConnectError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not connect to remote server: {exc}",
        )
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"Connection timed out after {req.timeout_seconds}s",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Unexpected error reaching remote server: {exc}",
        )


@router.post("/fetch-ingest")
async def fetch_and_ingest_remote_logs(
    req: RemoteSourceRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """
    Fetch security logs from any external server and optionally ingest them.

    Workflow:
    1. HTTP GET to `url` with configured auth
    2. Auto-detect format (JSON / NDJSON / CSV) or use `response_format`
    3. Map each record to SentinelLite schema using `field_map` overrides + auto-aliases
    4. If `preview_only=True`  → return preview + summary WITHOUT saving
    5. If `ingest_into_db=True` → persist events to DB, run ML detection
    """
    headers = _build_headers(req)
    auth = _get_auth(req)

    # ---- 1. Fetch remote data ----
    try:
        async with httpx.AsyncClient(
            timeout=req.timeout_seconds,
            follow_redirects=True,
        ) as client:
            response = await client.get(req.url, headers=headers, auth=auth)
    except httpx.ConnectError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Cannot connect to {req.url}: {exc}",
        )
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"Remote server timed out after {req.timeout_seconds}s",
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Unexpected fetch error: {exc}",
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Remote server returned HTTP {response.status_code}",
        )

    # ---- 2. Parse records ----
    content_type = response.headers.get("content-type", "")
    raw_records = _extract_records(response.content, content_type, req)

    if not raw_records:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "No records could be extracted from the remote response. "
                "Check `records_path`, `response_format`, or verify the endpoint returns data."
            ),
        )

    # Respect max_records cap
    raw_records = raw_records[: req.max_records]
    total_raw = len(raw_records)

    # ---- 3. Map to SentinelLite schema ----
    mapped_events: List[Dict[str, Any]] = []
    skipped = 0
    for i, row in enumerate(raw_records):
        ev = _map_record_to_event(row, req.field_map, req.source_label, i)
        if ev:
            mapped_events.append(ev)
        else:
            skipped += 1

    summary = _build_summary(mapped_events, total_raw, skipped, req.source_label)
    preview = _sample_preview(mapped_events, n=25)

    # ---- 4. Preview-only mode ----
    if req.preview_only or not req.ingest_into_db:
        return {
            "status": "preview",
            "source_url": req.url,
            "source_label": req.source_label,
            "preview_only": True,
            "ingested": False,
            "summary": summary,
            "sample_records": preview,
            "message": (
                f"Fetched {total_raw} raw records from {req.url}. "
                f"Mapped {len(mapped_events)} events. "
                "Set ingest_into_db=true to persist."
            ),
        }

    # ---- 5. Ingest into DB ----
    from sqlalchemy import insert
    from app.models.security_event import SecurityEvent
    from app.services.detection_service import DetectionService
    from app.services.incident_service import IncidentService

    inserted_ids: List[uuid.UUID] = [ev["id"] for ev in mapped_events]
    inserted_count = 0
    chunk_size = 500
    for i in range(0, len(mapped_events), chunk_size):
        chunk = mapped_events[i : i + chunk_size]
        await db.execute(insert(SecurityEvent), chunk)
        inserted_count += len(chunk)
    await db.flush()
    await db.commit()

    # Run ML detection & incident correlation directly for small/medium batches (<= 500),
    # or asynchronously for huge batches so newly pulled server logs surface alerts right away.
    alerts_created = 0
    incidents_created = 0
    if inserted_count <= 500:
        det_res = await DetectionService.run_detection(db, limit=inserted_count, event_ids=inserted_ids)
        alerts_created = int(det_res.get("alerts_created", 0))
        if alerts_created > 0:
            incidents_created = await IncidentService.correlate_alerts_into_incidents(db)
    else:
        async def _bg_detect() -> None:
            try:
                from app.core.database import async_session
                async with async_session() as bg_db:
                    await DetectionService.run_detection(
                        bg_db,
                        limit=min(inserted_count, 500),
                        event_ids=inserted_ids[:500],
                    )
                    await IncidentService.correlate_alerts_into_incidents(bg_db)
            except Exception:
                pass

        import asyncio
        asyncio.create_task(_bg_detect())

    return {
        "status": "ingested",
        "source_url": req.url,
        "source_label": req.source_label,
        "preview_only": False,
        "ingested": True,
        "events_inserted": inserted_count,
        "alerts_created": alerts_created,
        "incidents_created": incidents_created,
        "summary": summary,
        "sample_records": preview,
        "message": (
            f"Successfully fetched and ingested {inserted_count} remote log events from {req.url}. "
            + (
                f"Detected {alerts_created} alert(s) and correlated {incidents_created} incident(s)."
                if inserted_count <= 500
                else "ML detection running in the background."
            )
        ),
    }


@router.get("/field-aliases")
async def list_auto_field_aliases(
    current_user: User = Depends(get_current_user),
) -> Any:
    """Return the auto-alias map so the UI can show users what field names are auto-detected."""
    return {
        "sentinellite_fields": SENTINEL_FIELDS,
        "auto_aliases": _DEFAULT_ALIASES,
        "usage": (
            "If your remote log uses field names listed in auto_aliases, "
            "they are automatically mapped. Use field_map to override for custom column names."
        ),
    }
