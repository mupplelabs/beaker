"""Tests for Bambu Lab AMS slot mapping, AmsEventQueue upsert/debounce, consumption, and widget (#28, #17)."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    AmsEventQueue,
    Item,
    ItemStock,
    RestockStatus,
    StockTransaction,
    StorageLocation,
    TransactionReason,
)
from app.services import AuthService, InventoryService, SettingsService
from app.services.integrations import BambuService
from app.services.integrations.ams_sync_service import AmsSyncService


@pytest.fixture(autouse=True)
def _reset_ams_state():
    BambuService.set_test_overrides(mqtt_poller=None)
    AmsSyncService.reset_debounce_cache()
    yield
    BambuService.set_test_overrides(mqtt_poller=None)
    AmsSyncService.reset_debounce_cache()


async def _setup_app(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "beaker_ams_test.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("BAMBU_ENABLED", "true")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456")
    get_settings.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()

    app = create_app()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
    return app, factory


@pytest.mark.asyncio
async def test_ams_debounce_and_queue_event_creation(tmp_path: Path, monkeypatch):
    """(a) Identical reconnect payloads within debounce window do not duplicate or increment queue."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        payload = {
            "print": {
                "gcode_state": "IDLE",
                "ams": {
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "0",
                                    "tag_uid": "A1B2C3D4E5F6",
                                    "tray_type": "PLA",
                                    "tray_color": "FF5500FF",
                                    "vendor": "Bambu",
                                    "remain": 100,
                                }
                            ],
                        }
                    ]
                },
            }
        }
        async with factory() as session:
            await BambuService.process_event(session, payload, debounce_seconds=30.0)
            # Reconnect spam with identical payload immediately after
            await BambuService.process_event(session, payload, debounce_seconds=30.0)

            rows = (await session.execute(select(AmsEventQueue))).scalars().all()
            assert len(rows) == 1
            assert rows[0].rfid_uid == "A1B2C3D4E5F6"
            assert rows[0].status == "pending"
            assert rows[0].seen_count == 1
            assert rows[0].slot_index == 1
            assert rows[0].last_slot_index == 1
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_known_spool_rfid_sync_and_unload_restore(tmp_path: Path, monkeypatch):
    """(b) Known spool matched by rfid_uid moves to virtual Bambu AMS Slot location and restores on unload."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            shelf = await InventoryService.create_location(session, name="Filament Shelf")
            assert shelf.id is not None
            spool = await InventoryService.create_item(
                session,
                name="Bambu PLA Basic Red",
                plugin_type="filament",
                unit="g",
                initial_quantity=800.0,
                min_quantity=200.0,
                storage_location_id=shelf.id,
                attributes={"material": "PLA", "color_hex": "#FF0000", "rfid_uid": "DEADBEEF1234"},
                user_id=1,
            )
            assert spool.id is not None

            load_payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "1",
                                        "tag_uid": "DEADBEEF1234",
                                        "tray_type": "PLA",
                                        "tray_color": "FF0000FF",
                                        "remain": 80,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            snap = await BambuService.process_event(session, load_payload)
            slot2 = next(s for s in snap.slots if s.slot == 2)
            assert slot2.matched_item_id == spool.id

            ams_loc = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-slot-2")
                )
            ).scalar_one()
            assert ams_loc.name == "Bambu AMS Slot 2"
            stock = (
                await session.execute(select(ItemStock).where(ItemStock.item_id == spool.id))
            ).scalar_one()
            assert stock.storage_location_id == ams_loc.id

            # Unload slot 2 -> restores spool back to Filament Shelf
            unload_payload = {"print": {"gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "tray": []}]}}}
            await BambuService.process_event(session, unload_payload)
            stock_after = (
                await session.execute(select(ItemStock).where(ItemStock.item_id == spool.id))
            ).scalar_one()
            assert stock_after.storage_location_id == shelf.id
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_review_queue_vs_auto_create_mode(tmp_path: Path, monkeypatch):
    """(c) Admin setting switches unknown spool handling between review_queue and auto_create."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/admin/settings/bambu",
                data={
                    "enabled": "true",
                    "host": "192.168.1.90",
                    "port": "8883",
                    "serial": "01P00A123456",
                    "tls_present": "1",
                    "tls": "true",
                    "unknown_spool_mode": "auto_create",
                },
            )
            assert resp.status_code in (200, 303)

        async with factory() as session:
            cfg = await SettingsService.get_effective_bambu_config(session)
            assert cfg.unknown_spool_mode == "auto_create"

            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "CAFEBABE9999",
                                        "tray_type": "PETG",
                                        "tray_color": "00AAFFFF",
                                        "vendor": "Prusament",
                                        "remain": 100,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            snap = await BambuService.process_event(session, payload)
            slot1 = next(s for s in snap.slots if s.slot == 1)
            assert slot1.matched_item_id is not None

            created_item = await session.get(Item, slot1.matched_item_id)
            assert created_item is not None
            assert created_item.plugin_type == "filament"
            assert created_item.attributes.get("needs_weight") is True
            assert created_item.attributes.get("unverified") is True
            assert "needs_weight" in (created_item.attributes.get("tags") or [])

            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            assert evt.status == "auto_created"
            assert evt.matched_item_id == created_item.id
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_upsert_aggregation_with_and_without_rfid(tmp_path: Path, monkeypatch):
    """(d) Upsert aggregates repeated unknown rfid_uid across slots (seen_count==3) and falls back to (material, color_hex, vendor)."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            # Same unknown RFID seen in Slot 1, then Slot 2, then Slot 3
            for slot_idx in (0, 1, 2):
                payload = {
                    "print": {
                        "gcode_state": "IDLE",
                        "ams": {
                            "ams": [
                                {
                                    "id": "0",
                                    "tray": [
                                        {
                                            "id": str(slot_idx),
                                            "tag_uid": "11223344AABB",
                                            "tray_type": "PLA",
                                            "tray_color": "00FF00FF",
                                            "vendor": "Bambu",
                                            "remain": 100,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
                await BambuService.process_event(session, payload, debounce_seconds=0.0)

            rfid_rows = (
                await session.execute(
                    select(AmsEventQueue).where(AmsEventQueue.rfid_uid == "11223344AABB")
                )
            ).scalars().all()
            assert len(rfid_rows) == 1
            assert rfid_rows[0].status == "pending"
            assert rfid_rows[0].seen_count == 3
            assert rfid_rows[0].slot_index == 1
            assert rfid_rows[0].last_slot_index == 3

            # Fallback matching without rfid_uid over (material, color_hex, vendor)
            for slot_idx in (0, 3):
                no_rfid_payload = {
                    "print": {
                        "gcode_state": "IDLE",
                        "ams": {
                            "ams": [
                                {
                                    "id": "0",
                                    "tray": [
                                        {
                                            "id": str(slot_idx),
                                            "tray_type": "ASA",
                                            "tray_color": "222222FF",
                                            "vendor": "eSUN",
                                            "remain": 100,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
                await BambuService.process_event(session, no_rfid_payload, debounce_seconds=0.0)

            no_rfid_rows = (
                await session.execute(
                    select(AmsEventQueue).where(
                        AmsEventQueue.rfid_uid.is_(None),
                        AmsEventQueue.material == "ASA",
                    )
                )
            ).scalars().all()
            assert len(no_rfid_rows) == 1
            assert no_rfid_rows[0].seen_count == 2
            assert no_rfid_rows[0].last_slot_index == 4
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_accumulated_consumption_and_spool_consume_endpoint(tmp_path: Path, monkeypatch):
    """(e) Accumulated consumption is deducted on 1-click create; consume endpoint logs StockTransaction and triggers restock."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            # Unknown spool prints 82 g while pending in queue
            payload = {
                "print": {
                    "gcode_state": "FINISH",
                    "subtask_id": "job-ams-82g",
                    "filament_used_g": 82.0,
                    "ams": {
                        "tray_now": "0",
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "998877665544",
                                        "tray_type": "PLA",
                                        "tray_color": "FFFFFFFF",
                                        "vendor": "Bambu",
                                    }
                                ],
                            }
                        ],
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0)
            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            assert evt.accumulated_consumed_g == pytest.approx(82.0)

        async with factory() as session:
            # Enable filament plugin so filament_spool_watch widget is active on dashboard
            await SettingsService.update_many(
                session, {"plugin.filament.enabled": True}, user_id=1
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Dashboard widget should show pending badge and AMS slots
            dash = await client.get("/api/widgets/filament/filament_spool_watch")
            assert dash.status_code == 200
            assert "filament-ams-pending-badge" in dash.text
            assert "filament-ams-slots" in dash.text

            # 1-click Create Spool from queue
            create_resp = await client.post(
                f"/admin/integrations/bambu/queue/{evt.id}/create",
                data={"initial_weight_g": "1000.0"},
                headers={"HX-Request": "true"},
            )
            assert create_resp.status_code == 200

        async with factory() as session:
            updated_evt = await session.get(AmsEventQueue, evt.id)
            assert updated_evt is not None
            assert updated_evt.status == "processed"
            assert updated_evt.matched_item_id is not None

            spool_id = updated_evt.matched_item_id
            stock = (
                await session.execute(select(ItemStock).where(ItemStock.item_id == spool_id))
            ).scalar_one()
            assert stock.quantity == pytest.approx(918.0)

        # Consume 750 g via API endpoint -> 168 g left (below min_quantity=200 g) -> RestockStatus.NEEDED
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            consume_resp = await client.post(
                f"/api/plugins/filament/spools/{spool_id}/consume",
                json={"grams": 750.0, "note": "Print #42"},
            )
            assert consume_resp.status_code == 200
            data = consume_resp.json()
            assert data["ok"] is True
            assert data["remaining_net_g"] == pytest.approx(168.0)
            assert data["restock_status"] == RestockStatus.NEEDED.value

        async with factory() as session:
            txs = (
                await session.execute(
                    select(StockTransaction)
                    .where(
                        StockTransaction.item_id == spool_id,
                        StockTransaction.reason == TransactionReason.USAGE,
                    )
                    .order_by(StockTransaction.id.asc())
                )
            ).scalars().all()
            assert len(txs) >= 2
            assert txs[-1].delta == pytest.approx(-750.0)
    finally:
        await dispose_engine()
        get_settings.cache_clear()
