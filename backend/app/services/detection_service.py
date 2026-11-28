"""ML detection and alert generation service."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ml.predictor import predictor
from app.models.alert import Alert, Severity
from app.models.model_prediction import ModelPrediction
from app.models.security_event import SecurityEvent
from app.schemas.alert import AlertFilter

try:
    from ml.src.risk_scoring import calculate_risk_score, classify_severity
except ImportError:
    import math

    def calculate_risk_score(
        confidence: float,
        anomaly_score: float,
        event_frequency: float = 1.0,
        attack_type: str = "unknown",
    ) -> float:
        weights = {
            "normal": 0.0,
            "probe": 0.40,
            "portscan": 0.45,
            "port_scan": 0.45,
            "port scan": 0.45,
            "brute force": 0.80,
            "brute_force": 0.80,
            "web attack": 0.85,
            "web_attack": 0.85,
            "dos": 0.85,
            "ddos": 0.95,
            "unknown": 0.50,
        }
        conf = min(max(float(confidence), 0.0), 1.0)
        anom = min(max(float(anomaly_score), 0.0), 1.0)
        freq = min(math.log1p(max(event_frequency, 0.0)) / math.log1p(100.0), 1.0)
        w = weights.get(attack_type.lower().strip(), 0.50)
        return round(min(max((0.40 * conf + 0.25 * anom + 0.20 * freq + 0.15 * w) * 100.0, 0.0), 100.0), 2)

    def classify_severity(risk_score: float) -> str:
        if risk_score >= 80.0:
            return "critical"
        elif risk_score >= 60.0:
            return "high"
        elif risk_score >= 35.0:
            return "medium"
        return "low"

logger = logging.getLogger(__name__)


_CLASS_THREAT_ALIAS = {
    "ddos": "ddos",
    "dos": "dos",
    "brute force": "brute_force",
    "portscan": "port_scan",
    "port scan": "port_scan",
    "web attack": "web_attack",
    "normal": "normal",
}


class DetectionService:
    """Orchestrates ML detection on security events."""

    @staticmethod
    async def run_detection(
        db: AsyncSession,
        limit: int = 500,
        event_ids: Optional[List[uuid.UUID]] = None,
    ) -> Dict[str, Any]:
        """Fetch recent events that do not yet have alerts, run inference, and generate alerts."""
        # Find events without alerts (if event_ids specified, prioritize those exact events)
        subquery = select(Alert.event_id)
        stmt = select(SecurityEvent).where(~SecurityEvent.id.in_(subquery))
        if event_ids:
            stmt = stmt.where(SecurityEvent.id.in_(event_ids))
        stmt = (
            stmt.order_by(desc(SecurityEvent.created_at), desc(SecurityEvent.timestamp))
            .limit(limit)
        )
        result = await db.execute(stmt)
        events = list(result.scalars().all())

        # Precompute per-source-IP burst counts across recent batch for genuine frequency normalization
        ip_counts: Dict[str, int] = {}
        for ev in events:
            ip_counts[ev.source_ip] = ip_counts.get(ev.source_ip, 0) + 1

        # Also check total historical events per active source IP
        if ip_counts:
            hist_stmt = (
                select(SecurityEvent.source_ip, func.count(SecurityEvent.id))
                .where(SecurityEvent.source_ip.in_(list(ip_counts.keys())))
                .group_by(SecurityEvent.source_ip)
            )
            hist_rows = (await db.execute(hist_stmt)).all()
            for sip, cnt in hist_rows:
                ip_counts[sip] = max(ip_counts.get(sip, 1), int(cnt))

        alerts_created = 0
        normal_events = 0

        for event in events:
            features = {
                "dest_port": event.dest_port,
                "source_port": event.source_port,
                "protocol": event.protocol,
                "event_type": event.event_type,
            }
            if event.raw_data and isinstance(event.raw_data, dict):
                features.update(event.raw_data)

            prediction_result = predictor.predict_event(features)

            pred_label = prediction_result.get("prediction", "Normal")
            confidence = float(prediction_result.get("confidence", 0.95))
            anomaly_score = float(prediction_result.get("anomaly_score", 0.0))
            shap_values = prediction_result.get("shap_values", {})

            # Only generate an Alert if it's anomalous or an attack
            if pred_label.lower() != "normal" or anomaly_score > 0.65:
                # Real frequency burst for this source IP (capped at realistic 100-event burst window scaling)
                burst_freq = float(min(ip_counts.get(event.source_ip, 1), 100))
                mapped_type = _CLASS_THREAT_ALIAS.get(pred_label.lower().strip(), pred_label.lower().strip())

                # PortScan and lower-impact probes receive proportional threat weight (0.45) rather than 0.8
                risk_score = calculate_risk_score(
                    confidence=confidence,
                    anomaly_score=anomaly_score,
                    event_frequency=burst_freq if mapped_type != "port_scan" else min(burst_freq, 15.0),
                    attack_type="probe" if mapped_type == "port_scan" else (
                        "dos" if mapped_type == "web_attack" else mapped_type
                    ),
                )

                sev = Severity(classify_severity(risk_score))

                alert = Alert(
                    event_id=event.id,
                    alert_type=pred_label,
                    confidence=confidence,
                    anomaly_score=anomaly_score,
                    risk_score=risk_score,
                    severity=sev,
                )
                db.add(alert)
                await db.flush()

                # Record ModelPrediction
                model_pred = ModelPrediction(
                    alert_id=alert.id,
                    model_name="XGBoost+IsolationForest",
                    prediction=pred_label,
                    confidence=confidence,
                    shap_values=shap_values,
                )
                db.add(model_pred)
                alerts_created += 1
            else:
                normal_events += 1

        await db.commit()
        return {
            "events_analyzed": len(events),
            "alerts_created": alerts_created,
            "normal_events": normal_events,
        }

    @staticmethod
    async def list_alerts(
        db: AsyncSession,
        filters: AlertFilter,
    ) -> Tuple[List[Alert], int]:
        """List and filter alerts."""
        query = select(Alert)

        if filters.alert_type:
            query = query.where(Alert.alert_type.ilike(f"%{filters.alert_type}%"))
        if filters.severity:
            query = query.where(Alert.severity == filters.severity)
        if filters.min_risk_score is not None:
            query = query.where(Alert.risk_score >= filters.min_risk_score)
        if filters.max_risk_score is not None:
            query = query.where(Alert.risk_score <= filters.max_risk_score)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar_one()

        offset = (filters.page - 1) * filters.per_page
        query = query.order_by(desc(Alert.created_at)).offset(offset).limit(filters.per_page)
        result = await db.execute(query)
        items = list(result.scalars().all())

        return items, total

    @staticmethod
    async def get_prediction_for_event(db: AsyncSession, event_id: uuid.UUID) -> Optional[Alert]:
        """Fetch the alert associated with a specific event ID."""
        stmt = select(Alert).where(Alert.event_id == event_id)
        res = await db.execute(stmt)
        return res.scalar_one_or_none()

