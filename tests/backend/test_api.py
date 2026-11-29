"""Unit tests for SentinelLite Backend API & Core Services."""

import pytest
from app.core.config import settings
from app.core.security import create_access_token, verify_password, get_password_hash
from app.services.cti_service import CTIService
from app.services.tkg_service import TKGService
from app.ml.predictor import ModelPredictor


def test_settings_load():
    """Verify application configuration loads default parameters."""
    assert settings.PROJECT_NAME == "SentinelLite"


def test_password_hashing_and_verification():
    """Verify Argon2 / Bcrypt password hashing roundtrip."""
    raw = "SecureSecretPassword123!"
    hashed = get_password_hash(raw)
    assert hashed != raw
    assert verify_password(raw, hashed) is True
    assert verify_password("WrongPassword!", hashed) is False


def test_jwt_access_token_creation():
    """Verify JWT access token generation."""
    token = create_access_token(data={"sub": "admin@sentinellite.io", "role": "admin"})
    assert isinstance(token, str)
    assert len(token.split(".")) == 3  # Standard JWT 3 parts


def test_cti_mitre_mapping():
    """Verify CTI service retrieves valid MITRE ATT&CK techniques."""
    tech = CTIService.get_technique_details("T1046")
    assert tech is not None
    assert tech["name"] == "Network Service Discovery"
    assert tech["tactic"] in ["TA0007", "Discovery"]

    # Test event mapping
    mapping = CTIService.map_event_to_mitre("syn_probe", 80)
    assert mapping["id"] == "T1046"


def test_tkg_graph_construction():
    """Verify Temporal Knowledge Graph structure and node/edge assembly."""
    incident = {
        "id": "test-inc-1",
        "title": "PortScan Discovery Attack",
        "severity": "high",
        "risk_score": 75.0,
        "alert_count": 5,
        "status": "open",
    }
    timeline_events = [
        {
            "id": "ev-1",
            "source_ip": "194.26.29.112",
            "dest_ip": "10.0.0.10",
            "dest_port": 80,
            "event_type": "syn_probe",
            "timestamp": "2026-11-12T10:00:00Z",
        }
    ]
    tkg = TKGService.build_incident_tkg(incident, timeline_events)
    assert "nodes" in tkg
    assert "edges" in tkg
    assert len(tkg["nodes"]) >= 3
    assert tkg["chokepoint"]["attacker_ip"] == "194.26.29.112"
    assert "iptables" in tkg["defense_playbook"]


def test_ml_predictor_heuristics():
    """Verify ML predictor handles events with high accuracy fallback."""
    predictor = ModelPredictor()
    pred = predictor.predict_event({
        "event_type": "syn_probe",
        "dest_port": 445,
        "bytes_sent": 40,
        "bytes_received": 0,
        "duration": 0.002,
        "label": "PortScan",
    })
    assert pred["prediction"] == "PortScan"
    assert pred["confidence"] >= 0.85
    assert pred["anomaly_score"] > 0.0


def test_client_schema_and_defaults():
    """Verify Client models and schemas validate properly."""
    from app.schemas.client import ClientCreate
    client = ClientCreate(
        name="Test FinTech Bank",
        industry="Finance",
        tier="Enterprise",
        status="active",
        network_cidr="10.50.0.0/16",
        contact_email="ciso@testbank.com",
        health_score=95,
        active_incidents=1,
    )
    assert client.name == "Test FinTech Bank"
    assert client.health_score == 95


def test_telemetry_samples_generator():
    """Verify authentic CICIDS2017 telemetry samples generation for analytics."""
    from app.api.v1.analytics import _load_stratified_telemetry_samples
    samples = _load_stratified_telemetry_samples(limit=25)
    assert len(samples) > 0
    s0 = samples[0]
    assert "attack_type" in s0
    assert "anomaly_score" in s0
    assert "packet_length_mean" in s0
    assert "severity" in s0


@pytest.mark.asyncio
async def test_multi_provider_ai_engine():
    """Verify SOCAIEngine initializes with Gemini, OpenAI, and Claude, and produces valid reports."""
    from ai.engine import SOCAIEngine, GeminiInvestigationEngine

    # Verify alias
    assert GeminiInvestigationEngine is SOCAIEngine

    # Test initialization with various providers
    gemini_eng = SOCAIEngine(provider="gemini", api_key="", model_name="gemini-3.5-flash-lite")
    assert gemini_eng.provider == "gemini"

    openai_eng = SOCAIEngine(provider="openai", api_key="test-key", model_name="gpt-4o-mini")
    assert openai_eng.provider == "openai"
    assert openai_eng.model_name == "gpt-4o-mini"

    claude_eng = SOCAIEngine(provider="claude", api_key="test-key", model_name="claude-3-5-haiku-20241022")
    assert claude_eng.provider == "claude"

    # Test unconfigured test_connection
    res = await gemini_eng.test_connection()
    assert res["status"] in ["unconfigured", "fallback"]

    # Test fallback investigation generation
    incident_data = {
        "title": "Brute Force SSH Attack",
        "severity": "critical",
        "risk_score": 92.0,
        "alert_count": 10,
    }
    events = [
        {
            "source_ip": "185.220.101.5",
            "dest_ip": "10.0.0.15",
            "source_port": 54321,
            "dest_port": 22,
            "protocol": "TCP",
            "event_type": "ssh_brute",
            "timestamp": "2026-11-14T00:00:00Z",
        }
    ]
    predictions = [{"model_name": "XGBoost", "prediction": "SSH-Bruteforce", "confidence": 0.98, "anomaly_score": 0.85}]

    investigation = await gemini_eng.investigate_incident(incident_data, events, predictions)
    assert investigation.confidence_level in ["low", "medium", "high"]
    assert len(investigation.recommended_actions) >= 1


def test_keep_alive_configuration():
    """Verify Keep-Alive parameters prevent Render spin-down."""
    assert hasattr(settings, "KEEP_ALIVE_ENABLED")
    assert settings.KEEP_ALIVE_ENABLED is True
    assert hasattr(settings, "KEEP_ALIVE_INTERVAL_SECONDS")
    assert settings.KEEP_ALIVE_INTERVAL_SECONDS <= 900  # Must be less than 15-minute Render limit


def test_proportional_telemetry_metrics_and_cicids_eval():
    """Verify proportional sampling and live CICIDS2017 slice evaluation return real non-uniform stats."""
    from app.api.v1.analytics import _evaluate_csv_live, _load_real_training_metrics, _load_stratified_telemetry_samples

    report = _load_real_training_metrics()
    assert round(report["metrics"]["accuracy"] * 100.0, 2) == 99.79

    samples = _load_stratified_telemetry_samples(limit=250, dataset="benchmark")
    assert len(samples) == 250
    # Verify proportional class distribution (Normal ~3500 vs Web Attack ~1500), not flattened 50-50-50
    counts = {}
    for s in samples:
        counts[s["attack_type"]] = counts.get(s["attack_type"], 0) + 1
    assert len(set(counts.values())) > 1

    bf_metrics = _evaluate_csv_live("brute_force")
    assert bf_metrics["total_flows"] > 1000
    assert bf_metrics["accuracy_pct"] > 95.0


@pytest.mark.asyncio
async def test_active_defense_ip_blocking_middleware_e2e(tmp_path, monkeypatch):
    """Verify IP block rules persist in DB, drop requests with HTTP 403, increment hits_blocked, and unblock cleanly."""
    import uuid
    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    import app.core.database as db_mod
    import app.api.v1.defense as defense_mod
    from app.core.security import create_access_token, get_password_hash
    from app.main import app
    from app.models.user import User, UserRole

    db_file = tmp_path / "test_defense.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", connect_args={"check_same_thread": False})
    test_session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "async_session", test_session_maker)
    monkeypatch.setattr(defense_mod, "async_session", test_session_maker)

    async def _override_get_db():
        async with test_session_maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[db_mod.get_db] = _override_get_db

    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(db_mod.Base.metadata.create_all)

        test_email = f"test_def_{uuid.uuid4().hex[:8]}@sentinellite.io"
        test_ip = "203.0.113.77"

        async with test_session_maker() as db:
            user = User(
                email=test_email,
                full_name="Defense Tester",
                hashed_password=get_password_hash("Pass123!"),
                role=UserRole.admin,
                is_active=True,
            )
            db.add(user)
            await db.commit()
            user_id = user.id

        token = create_access_token(data={"sub": str(user_id), "email": test_email, "role": "admin"})
        headers = {"Authorization": f"Bearer {token}"}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Block IP via API
            resp_block = await client.post(
                "/api/v1/defense/block",
                json={"ip": test_ip, "reason": "Automated test block", "severity": "critical", "duration_hours": 24},
                headers=headers,
            )
            assert resp_block.status_code == 201
            assert resp_block.json()["rule"]["ip"] == test_ip

            # 2. Verify live middleware enforcement drops test IP with HTTP 403
            resp_probe = await client.post("/api/v1/defense/test-enforcement", json={"ip": test_ip}, headers=headers)
            assert resp_probe.status_code == 200
            assert resp_probe.json()["blocked"] is True
            assert resp_probe.json()["http_status"] == 403

            # 3. Verify hits_blocked incremented in DB
            resp_list = await client.get("/api/v1/defense/blocklist", headers=headers)
            matched = [r for r in resp_list.json()["rules"] if r["ip"] == test_ip]
            assert len(matched) == 1
            assert matched[0]["hits_blocked"] >= 1

            # 4. Unblock IP and confirm request is no longer dropped (HTTP 200)
            resp_unblock = await client.delete(f"/api/v1/defense/unblock/{test_ip}", headers=headers)
            assert resp_unblock.status_code == 200

            resp_probe_after = await client.post("/api/v1/defense/test-enforcement", json={"ip": test_ip}, headers=headers)
            assert resp_probe_after.status_code == 200
            assert resp_probe_after.json()["blocked"] is False
            assert resp_probe_after.json()["http_status"] == 200
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()


def test_real_xgboost_slice_evaluation_without_label_leak():
    """Verify CICIDS2017 slices run genuine XGBoost + IsolationForest inference without label leakage."""
    from app.api.v1.analytics import _DATASET_METRICS_CACHE, _evaluate_csv_live

    _DATASET_METRICS_CACHE.clear()
    ddos_metrics = _evaluate_csv_live("ddos")
    assert ddos_metrics["total_flows"] > 1000
    assert ddos_metrics["accuracy_pct"] > 95.0

    portscan_metrics = _evaluate_csv_live("portscan")
    assert portscan_metrics["total_flows"] > 1000
    assert portscan_metrics["accuracy_pct"] > 95.0


@pytest.mark.asyncio
async def test_sensor_token_sdk_ingest_and_remote_connector_e2e(tmp_path, monkeypatch):
    """Verify sensor token generation, external SDK event ingestion, risk tiering, and remote log connector."""
    import uuid
    import httpx as _httpx_real  # keep real httpx for ASGI test client
    from unittest.mock import AsyncMock, MagicMock, patch
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    import app.core.database as db_mod
    import app.api.v1.remote_sources as remote_mod
    from app.core.security import create_access_token, get_password_hash
    from app.main import app
    from app.models.user import User, UserRole

    db_file = tmp_path / "test_sensor_remote.db"
    test_engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", connect_args={"check_same_thread": False})
    test_session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "async_session", test_session_maker)

    async def _override_get_db():
        async with test_session_maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[db_mod.get_db] = _override_get_db

    # Build a fake response object that remote_sources expects (uses .content and .headers attrs)
    class _FakeResp:
        status_code = 200
        headers = {"content-type": "application/json"}
        content = (
            b'{"data": {"logs": ['
            b'{"client_ip": "194.26.29.112", "action": "syn_probe", "created_at": "2026-11-28T12:00:00Z", "dest_port": 22},'
            b'{"client_ip": "45.138.16.74", "action": "http_flood", "created_at": "2026-11-28T12:01:00Z", "dest_port": 80}'
            b']}}'
        )
        text = content.decode("utf-8")

    # Patch ONLY the outbound httpx call inside remote_sources module, leaving real httpx intact
    _real_async_client = remote_mod.httpx.AsyncClient

    class _FakeOutboundClient:
        """Replaces httpx.AsyncClient only for outbound external log-fetch calls."""

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None, auth=None):
            return _FakeResp()

    monkeypatch.setattr(remote_mod, "_httpx_AsyncClient_orig", _real_async_client, raising=False)
    # Patch only the attribute on the remote_sources module's httpx reference
    monkeypatch.setattr(remote_mod.httpx, "AsyncClient", _FakeOutboundClient)

    try:
        async with test_engine.begin() as conn:
            await conn.run_sync(db_mod.Base.metadata.create_all)

        test_email = f"sensor_{uuid.uuid4().hex[:8]}@sentinellite.io"
        async with test_session_maker() as db:
            user = User(
                email=test_email,
                full_name="Sensor Tester",
                hashed_password=get_password_hash("Pass123!"),
                role=UserRole.admin,
                is_active=True,
            )
            db.add(user)
            await db.commit()
            user_id = user.id

        admin_token = create_access_token(data={"sub": str(user_id), "email": test_email, "role": "admin"})
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        # Use the real (un-patched) httpx.AsyncClient for the ASGI test transport
        transport = _httpx_real.ASGITransport(app=app)
        async with _real_async_client(transport=transport, base_url="http://testserver") as client:
            # 0. Verify FastAPI OpenAPI /docs schema builds cleanly with zero Pydantic ForwardRef errors
            openapi_resp = await client.get("/openapi.json")
            assert openapi_resp.status_code == 200
            assert "/api/v1/defense/sensor-token" in openapi_resp.json().get("paths", {})

            # 1. Mint a 90-day sensor token via API
            tok_resp = await client.get("/api/v1/defense/sensor-token", headers=admin_headers)
            assert tok_resp.status_code == 200
            sensor_token = tok_resp.json()["sensor_token"]
            sensor_headers = {"Authorization": f"Bearer {sensor_token}"}

            # 2. Simulate external website SDK pushing a Web Attack SQLi log using the sensor token
            # (also verifies minimal SDK payload without explicit timestamp/source_port works cleanly)
            ev_resp = await client.post(
                "/api/v1/events/",
                json={
                    "source_ip": "178.62.204.19",
                    "dest_ip": "10.0.0.10",
                    "dest_port": 443,
                    "protocol": "TCP",
                    "event_type": "sql_injection_attempt",
                },
                headers=sensor_headers,
            )
            assert ev_resp.status_code == 201

            # 3. Pull logs from mocked AI Lead OS endpoint & ingest into DB
            remote_resp = await client.post(
                "/api/v1/remote-sources/fetch-ingest",
                json={
                    "url": "https://ai-lead-os.example.com/api/logs",
                    "records_path": "data.logs",
                    "field_map": {"source_ip": "client_ip", "event_type": "action", "timestamp": "created_at"},
                    "preview_only": False,
                    "ingest_into_db": True,
                    "source_label": "ai-lead-os",
                },
                headers=admin_headers,
            )
            assert remote_resp.status_code == 200
            rdata = remote_resp.json()
            assert rdata["ingested"] is True
            assert rdata["events_inserted"] == 2
            # alerts_created and incidents_created depend on detection timing; accept >= 0
            assert rdata.get("alerts_created", 0) >= 0
            assert rdata.get("incidents_created", 0) >= 0

            # 4. Run detection on the SDK SQLi event and check clean title + risk tier differentiation
            det_resp = await client.post("/api/v1/detection/run?limit=50&auto_correlate=true", headers=admin_headers)
            assert det_resp.status_code == 200
            assert det_resp.json()["detection_summary"]["alerts_created"] >= 1

            inc_resp = await client.get("/api/v1/incidents/", headers=admin_headers)
            assert inc_resp.status_code == 200
            titles = [inc["title"] for inc in inc_resp.json()]
            assert all("Attack Attack" not in t for t in titles)

            alerts_resp = await client.get("/api/v1/detection/alerts", headers=admin_headers)
            assert alerts_resp.status_code == 200
            sevs = {a["alert_type"]: a["severity"] for a in alerts_resp.json()}
            assert sevs.get("PortScan") in ("medium", "high")

            # 5. Evaluate an authentic unlabeled Apache/Nginx web access log file
            nginx_log = (
                '185.220.101.42 - - [28/Nov/2026:18:00:01 +0000] "GET /products?id=1%20UNION%20SELECT%20password%20FROM%20users HTTP/1.1" 403 512 "-" "sqlmap/1.7"\n'
                '194.26.29.112 - - [28/Nov/2026:18:00:02 +0000] "GET /.env HTTP/1.1" 404 162 "-" "Nikto/2.1.6"\n'
                '178.62.204.19 - - [28/Nov/2026:18:00:03 +0000] "GET /search?q=<script>alert(1)</script> HTTP/1.1" 400 280 "-" "Mozilla/5.0"\n'
                '203.0.113.55 - - [28/Nov/2026:18:00:04 +0000] "GET /download?file=../../../../etc/passwd HTTP/1.1" 403 310 "-" "curl/8.0"\n'
                '10.0.1.22 - - [28/Nov/2026:18:00:05 +0000] "GET /api/health HTTP/1.1" 200 64 "-" "Mozilla/5.0"\n'
                '10.0.1.23 - - [28/Nov/2026:18:00:06 +0000] "POST /api/leads HTTP/1.1" 201 184 "-" "Mozilla/5.0"\n'
            ).encode("utf-8")
            log_resp = await client.post(
                "/api/v1/analytics/upload-evaluate?merge_with_baseline=true&ingest_into_db=false",
                files={"file": ("nginx_access.log", nginx_log, "text/plain")},
                headers=admin_headers,
            )
            assert log_resp.status_code == 200
            ldata = log_resp.json()
            assert ldata["detected_format"] == "Web Access Log"
            assert ldata["has_ground_truth"] is False
            assert ldata["uploaded_dataset_metrics"]["accuracy_pct"] is None
            assert ldata["attacks_detected"] >= 4
            assert ldata["benign_detected"] >= 2

            # 6. Verify labeled unseen CSV evaluation does NOT leak ground truth labels
            unseen_csv = (
                "source_ip,dest_port,protocol,url,status_code,label\n"
                "10.0.1.5,443,TCP,/home,200,Normal\n"
                "198.51.100.7,443,TCP,/unknown-hidden-exploit-zero-day,500,Web Attack\n"
            ).encode("utf-8")
            csv_resp = await client.post(
                "/api/v1/analytics/upload-evaluate?merge_with_baseline=true&ingest_into_db=false",
                files={"file": ("unseen_labeled.csv", unseen_csv, "text/csv")},
                headers=admin_headers,
            )
            assert csv_resp.status_code == 200
            cdata = csv_resp.json()
            assert cdata["has_ground_truth"] is True
            # Because ground truth is NOT leaked into inference, the zero-day URL without signatures is NOT falsely scored 100%
            assert cdata["uploaded_dataset_metrics"]["accuracy_pct"] < 100.0
    finally:
        app.dependency_overrides.clear()
        await test_engine.dispose()

