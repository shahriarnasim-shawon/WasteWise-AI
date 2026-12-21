"""
Unit & Integration tests for Edge / Offline Outbox Sync:
1. Offline queueing (unique event_id, synced=False, /api/sync/status count)
2. Idempotent re-sync (/api/sync/ingest ignores duplicate event_ids)
3. Partial failure & mid-batch drop recovery (events remain unsynced until acked)
"""

import uuid
import pytest
import httpx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.main import app
from app.db.session import Base, get_db
from app.db.models import WasteEvent
from app.api.sync import sync_unsynced_batch


@pytest.fixture
def isolated_db():
    """Creates an isolated in-memory SQLite database per test."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield db
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_outbox_offline_queueing(isolated_db):
    """Scan events created offline are queued with unique event_id and synced=False."""
    client = TestClient(app)

    # Trigger two replay scans while offline (no CLOUD_SYNC_URL active)
    r1 = client.post("/api/scan/replay/step?frame_index=0")
    r2 = client.post("/api/scan/replay/step?frame_index=1")
    assert r1.status_code == 200
    assert r2.status_code == 200

    events = isolated_db.query(WasteEvent).all()
    assert len(events) >= 2
    event_ids = [e.event_id for e in events]
    assert all(eid is not None and len(eid) > 0 for eid in event_ids)
    assert len(set(event_ids)) == len(events)
    assert all(e.synced is False for e in events)

    status_res = client.get("/api/sync/status")
    assert status_res.status_code == 200
    assert status_res.json()["unsynced_count"] == len(events)


def test_outbox_idempotent_ingest(isolated_db):
    """POST /api/sync/ingest ignores duplicate event_ids across batches and within a batch."""
    client = TestClient(app)
    eid_1 = str(uuid.uuid4())
    eid_2 = str(uuid.uuid4())

    batch = {
        "events": [
            {
                "event_id": eid_1,
                "station_id": "station-dish-return-1",
                "meal_period": "lunch",
                "food_class": "rice",
                "estimated_grams": 120.0,
                "cost_value_bdt": 15.0,
                "sales_value_bdt": 30.0,
                "plate_state": "partial_leftover",
                "coverage_ratio": 0.25,
                "confidence": 0.91,
                "waste_category": "compost",
                "is_mock": False,
            },
            {
                "event_id": eid_2,
                "station_id": "station-dish-return-1",
                "meal_period": "lunch",
                "food_class": "daal",
                "estimated_grams": 45.0,
                "cost_value_bdt": 8.0,
                "sales_value_bdt": 15.0,
                "plate_state": "partial_leftover",
                "coverage_ratio": 0.12,
                "confidence": 0.87,
                "waste_category": "animal_feed",
                "is_mock": False,
            },
        ]
    }

    # First ingest
    res1 = client.post("/api/sync/ingest", json=batch)
    assert res1.status_code == 200
    d1 = res1.json()
    assert d1["inserted"] == 2
    assert d1["duplicates_ignored"] == 0
    assert set(d1["accepted_event_ids"]) == {eid_1, eid_2}

    # Re-sync exact same batch (plus an in-batch duplicate of eid_1)
    replay_batch = {"events": batch["events"] + [batch["events"][0]]}
    res2 = client.post("/api/sync/ingest", json=replay_batch)
    assert res2.status_code == 200
    d2 = res2.json()
    assert d2["inserted"] == 0
    assert d2["duplicates_ignored"] == 3
    assert isolated_db.query(WasteEvent).count() == 2


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_outbox_partial_failure_and_recovery(isolated_db):
    """
    If connection drops mid-batch or only part of a batch is acknowledged,
    unacknowledged events remain synced=False and are recovered on retry.
    """
    for i in range(3):
        isolated_db.add(
            WasteEvent(
                event_id=f"evt-{i}",
                food_class="rice",
                estimated_grams=50.0 + i,
                cost_value_bdt=10.0,
                sales_value_bdt=20.0,
                plate_state="partial_leftover",
                waste_category="compost",
                synced=False,
            )
        )
    isolated_db.commit()

    # 1. Simulate connection drop (503 / network error on all retries)
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Network dropped mid-batch", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as mock_client:
        res_fail = await sync_unsynced_batch(
            db=isolated_db,
            cloud_url="https://cloud.example.com/api/sync/ingest",
            batch_size=10,
            client=mock_client,
            max_retries=2,
            base_backoff=0.01,
        )

    assert res_fail["synced"] == 0
    assert res_fail["remaining"] == 3
    assert res_fail["error"] is not None
    assert isolated_db.query(WasteEvent).filter(WasteEvent.synced == False).count() == 3  # noqa: E712

    # 2. Simulate partial acknowledgment (server only confirms evt-0 and evt-1)
    def partial_ack_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "inserted": 2,
                "duplicates_ignored": 0,
                "accepted_event_ids": ["evt-0", "evt-1"],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(partial_ack_handler)) as mock_client:
        res_partial = await sync_unsynced_batch(
            db=isolated_db,
            cloud_url="https://cloud.example.com/api/sync/ingest",
            batch_size=10,
            client=mock_client,
            max_retries=2,
            base_backoff=0.01,
        )

    assert res_partial["synced"] == 2
    assert res_partial["remaining"] == 1
    assert res_partial["error"] is None

    # 3. Remaining evt-2 is synced cleanly on next cycle
    def full_ack_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "inserted": 1,
                "duplicates_ignored": 0,
                "accepted_event_ids": ["evt-2"],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(full_ack_handler)) as mock_client:
        res_final = await sync_unsynced_batch(
            db=isolated_db,
            cloud_url="https://cloud.example.com/api/sync/ingest",
            batch_size=10,
            client=mock_client,
            max_retries=2,
            base_backoff=0.01,
        )

    assert res_final["synced"] == 1
    assert res_final["remaining"] == 0
    assert res_final["error"] is None
