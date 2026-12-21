"""
Outbox Synchronization API & Background Worker for WasteWiseAI Edge Mode.
Provides idempotent cloud ingestion (`POST /api/sync/ingest`), outbox status
(`GET /api/sync/status`), and batched retry-with-backoff sync when CLOUD_SYNC_URL is set.
"""

import asyncio
import logging
from datetime import datetime
from typing import List, Optional, Dict, Any

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import WasteEvent
from app.db.session import SessionLocal, get_db

logger = logging.getLogger("wastewise.sync")

router = APIRouter(prefix="/sync", tags=["Edge Outbox Sync"])


class SyncEventPayload(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=64)
    timestamp: Optional[datetime] = None
    station_id: str = "station-dish-return-1"
    meal_period: str = "lunch"
    food_class: str = "none"
    estimated_grams: float = 0.0
    cost_value_bdt: float = 0.0
    sales_value_bdt: float = 0.0
    plate_state: str = "partial_leftover"
    coverage_ratio: float = 0.0
    confidence: float = 0.0
    waste_category: str = "general"
    image_ref: Optional[str] = None
    is_mock: bool = True


class SyncIngestRequest(BaseModel):
    events: List[SyncEventPayload] = Field(default_factory=list)


class SyncIngestResponse(BaseModel):
    success: bool
    inserted: int
    duplicates_ignored: int
    accepted_event_ids: List[str]


@router.get("/status")
def get_sync_status(db: Session = Depends(get_db)):
    """Returns current outbox queue depth and cloud sync configuration state."""
    unsynced_count = db.query(WasteEvent).filter(WasteEvent.synced == False).count()  # noqa: E712
    total_events = db.query(WasteEvent).count()
    return {
        "unsynced_count": unsynced_count,
        "total_events": total_events,
        "cloud_sync_configured": bool(settings.CLOUD_SYNC_URL),
    }


@router.post("/ingest", response_model=SyncIngestResponse)
def ingest_sync_batch(payload: SyncIngestRequest, db: Session = Depends(get_db)):
    """
    Idempotent cloud ingest endpoint.
    Duplicate event_ids (already in DB or repeated in the same batch) are ignored.
    """
    if not payload.events:
        return SyncIngestResponse(
            success=True,
            inserted=0,
            duplicates_ignored=0,
            accepted_event_ids=[],
        )

    incoming_ids = [e.event_id for e in payload.events]
    existing_rows = (
        db.query(WasteEvent.event_id)
        .filter(WasteEvent.event_id.in_(incoming_ids))
        .all()
    )
    seen_ids = {row[0] for row in existing_rows}

    inserted = 0
    duplicates_ignored = 0
    accepted_ids: List[str] = []

    for item in payload.events:
        accepted_ids.append(item.event_id)
        if item.event_id in seen_ids:
            duplicates_ignored += 1
            continue

        seen_ids.add(item.event_id)
        evt = WasteEvent(
            event_id=item.event_id,
            timestamp=item.timestamp or datetime.utcnow(),
            station_id=item.station_id,
            meal_period=item.meal_period,
            food_class=item.food_class,
            estimated_grams=item.estimated_grams,
            cost_value_bdt=item.cost_value_bdt,
            sales_value_bdt=item.sales_value_bdt,
            plate_state=item.plate_state,
            coverage_ratio=item.coverage_ratio,
            confidence=item.confidence,
            waste_category=item.waste_category,
            image_ref=item.image_ref,
            is_mock=item.is_mock,
            synced=True,
        )
        db.add(evt)
        inserted += 1

    if inserted > 0:
        db.commit()

    return SyncIngestResponse(
        success=True,
        inserted=inserted,
        duplicates_ignored=duplicates_ignored,
        accepted_event_ids=accepted_ids,
    )


def _serialize_event(evt: WasteEvent) -> Dict[str, Any]:
    return {
        "event_id": evt.event_id,
        "timestamp": evt.timestamp.isoformat() if evt.timestamp else None,
        "station_id": evt.station_id,
        "meal_period": evt.meal_period,
        "food_class": evt.food_class,
        "estimated_grams": evt.estimated_grams,
        "cost_value_bdt": evt.cost_value_bdt,
        "sales_value_bdt": evt.sales_value_bdt,
        "plate_state": evt.plate_state,
        "coverage_ratio": evt.coverage_ratio,
        "confidence": evt.confidence,
        "waste_category": evt.waste_category,
        "image_ref": evt.image_ref,
        "is_mock": evt.is_mock,
    }


async def sync_unsynced_batch(
    db: Session,
    cloud_url: str,
    batch_size: int = 25,
    client: Optional[httpx.AsyncClient] = None,
    max_retries: int = 3,
    base_backoff: float = 0.5,
) -> Dict[str, Any]:
    """
    Sends up to `batch_size` unsynced WasteEvents to `cloud_url` with retry and
    exponential backoff. Events are only marked `synced=True` after a 2xx response;
    if the connection drops mid-batch, nothing is marked synced and nothing is lost.
    """
    pending = (
        db.query(WasteEvent)
        .filter(WasteEvent.synced == False)  # noqa: E712
        .order_by(WasteEvent.id.asc())
        .limit(batch_size)
        .all()
    )
    if not pending:
        return {"synced": 0, "remaining": 0, "attempts": 0, "error": None}

    payload = {"events": [_serialize_event(e) for e in pending]}
    last_error: Optional[str] = None
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=10.0)

    try:
        for attempt in range(max_retries):
            try:
                resp = await http_client.post(cloud_url, json=payload)
                resp.raise_for_status()

                data = {}
                try:
                    data = resp.json()
                except Exception:
                    data = {}

                accepted = set(data.get("accepted_event_ids", [e.event_id for e in pending]))
                marked = 0
                for evt in pending:
                    if evt.event_id in accepted:
                        evt.synced = True
                        marked += 1
                db.commit()

                remaining = db.query(WasteEvent).filter(WasteEvent.synced == False).count()  # noqa: E712
                return {
                    "synced": marked,
                    "remaining": remaining,
                    "attempts": attempt + 1,
                    "error": None,
                }
            except Exception as exc:
                last_error = str(exc)
                if attempt < max_retries - 1:
                    await asyncio.sleep(base_backoff * (2 ** attempt))
    finally:
        if owns_client:
            await http_client.aclose()

    remaining = db.query(WasteEvent).filter(WasteEvent.synced == False).count()  # noqa: E712
    return {
        "synced": 0,
        "remaining": remaining,
        "attempts": max_retries,
        "error": last_error,
    }


async def outbox_sync_loop():
    """Background worker that drains unsynced events to CLOUD_SYNC_URL."""
    while True:
        try:
            if settings.CLOUD_SYNC_URL:
                db = SessionLocal()
                try:
                    res = await sync_unsynced_batch(
                        db=db,
                        cloud_url=settings.CLOUD_SYNC_URL,
                        batch_size=settings.SYNC_BATCH_SIZE,
                    )
                    if res.get("error"):
                        logger.warning("Outbox sync batch failed: %s", res["error"])
                finally:
                    db.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Outbox sync loop error: %s", exc)

        await asyncio.sleep(settings.SYNC_INTERVAL_SECONDS)
