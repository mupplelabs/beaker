"""Tests for Bambu Lab AMS slot mapping, AmsEventQueue upsert/debounce, consumption, and widget (#28, #17)."""

from __future__ import annotations

import json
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
    from plugins.filament import bambu_profiles as _bp

    monkeypatch.setattr(
        _bp,
        "default_bambu_profile_cache_path",
        lambda: tmp_path / "bambu_tray_info_idx.json",
    )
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
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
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

            ams_parent = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-01p00a123456")
                )
            ).scalar_one()
            ams_loc = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-01p00a123456-slot-2")
                )
            ).scalar_one()
            assert ams_loc.name == "AMS Slot 2"
            assert ams_loc.parent_id == ams_parent.id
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
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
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
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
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
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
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


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


def test_resolve_color_name_bambu_table_and_rgb_fallback():
    """Hex-to-color resolution uses Bambu Lab table (context-aware) and RGB distance fallback."""
    from plugins.filament.schema import resolve_color_name

    assert resolve_color_name("#FFFFFF", sub_brand="Bambu Lab PLA Basic", material="PLA") == "Jade-Weiß"
    assert resolve_color_name("#FFFFFF", sub_brand="Bambu Lab PETG Matte", material="PETG") == "White"
    assert resolve_color_name("#C12E1F", sub_brand="Bambu Lab PETG HF", material="PETG") == "Rot"
    assert resolve_color_name("#000000") == "Schwarz"
    assert resolve_color_name("#7D6556") == "Brown"
    # Arbitrary hex codes not in exact table fall back to nearest basic color by RGB distance
    assert resolve_color_name("#DC2628") == "Rot"
    assert resolve_color_name("#7C5836") == "Brown"
    assert resolve_color_name("") == ""


@pytest.mark.asyncio
async def test_ams_tray_sub_brands_ui_and_create_spool_metadata(tmp_path: Path, monkeypatch):
    """Parse tray_sub_brands & tray_info_idx, render full labels in UI, and copy metadata on Create Spool."""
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
                                    "tag_uid": "AA11BB22CC33",
                                    "tray_type": "PETG",
                                    "tray_sub_brands": "Bambu Lab PETG Matte",
                                    "tray_info_idx": "GFG01",
                                    "tray_color": "FFFFFFFF",
                                    "remain": 85,
                                },
                                {
                                    "id": "1",
                                    "tag_uid": "DD44EE55FF66",
                                    "tray_type": "PETG",
                                    "tray_sub_brands": "Bambu Lab PETG HF",
                                    "tray_info_idx": "GFG02",
                                    "tray_color": "C12E1FFF",
                                    "remain": 70,
                                },
                                {
                                    "id": "2",
                                    "tray_type": "PLA",
                                    "tray_sub_brands": "SUNLU Wood PLA",
                                    "tray_color": "7C5836FF",
                                    "remain": 60,
                                },
                                {
                                    "id": "3",
                                    "tag_uid": "1122AABB3344",
                                    "tray_type": "PLA",
                                    "tray_sub_brands": "Bambu Lab PLA Basic",
                                    "tray_info_idx": "GFA00",
                                    "tray_color": "FFFFFFFF",
                                    "remain": 95,
                                },
                            ],
                        }
                    ]
                },
            }
        }

        async with factory() as session:
            snapshot = await BambuService.process_event(session, payload, debounce_seconds=0.0)
            assert snapshot.slots[0].vendor == "Bambu Lab"
            assert snapshot.slots[0].material_label == "PETG Matte"
            assert snapshot.slots[0].tray_info_idx == "GFG01"
            assert snapshot.slots[0].color_name == "White"
            assert snapshot.slots[0].display_material == "Bambu Lab PETG Matte"

            assert snapshot.slots[1].display_material == "Bambu Lab PETG HF"
            assert snapshot.slots[1].color_name == "#C12E1F"
            assert snapshot.slots[1].color_is_fallback is True

            assert snapshot.slots[2].vendor == "SUNLU"
            assert snapshot.slots[2].material_label == "Wood PLA"
            assert snapshot.slots[2].display_material == "SUNLU Wood PLA"
            assert snapshot.slots[2].color_name == ""
            assert snapshot.slots[2].suggested_color_name == "Brown"

            assert snapshot.slots[3].vendor == "Bambu Lab"
            assert snapshot.slots[3].material_label == "PLA Basic"
            assert snapshot.slots[3].display_material == "Bambu Lab PLA Basic"
            assert snapshot.slots[3].color_name == "Jade White"

            evts = (
                await session.execute(select(AmsEventQueue).order_by(AmsEventQueue.slot_index.asc()))
            ).scalars().all()
            assert len(evts) == 4
            assert evts[0].material_label == "PETG Matte"
            assert evts[0].color_name == "White"
            assert evts[3].material_label == "PLA Basic"
            assert evts[3].color_name == "Jade White"
            slot4_evt_id = evts[3].id
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90"},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            admin_resp = await client.get("/admin?tab=hardware")
            assert admin_resp.status_code == 200
            assert "AMS Overview (Slots 1–4" not in admin_resp.text
            assert 'href="/inventory?domain=filament&tab=ams"' in admin_resp.text
            assert 'href="/items/capture?domain=filament&tab=ams"' not in admin_resp.text

            cap_resp = await client.get("/inventory?domain=filament")
            assert cap_resp.status_code == 200
            assert "Bambu Lab PETG Matte" in cap_resp.text
            assert "Bambu Lab PETG HF" in cap_resp.text
            assert "SUNLU Wood PLA" in cap_resp.text
            assert "Bambu Lab PLA Basic" in cap_resp.text
            assert "Jade White" in cap_resp.text
            assert "RFID: 1122AABB3344" in cap_resp.text

            create_resp = await client.post(
                f"/admin/integrations/bambu/queue/{slot4_evt_id}/create",
                data={"initial_weight_g": "1000.0"},
                headers={"HX-Request": "true"},
            )
            assert create_resp.status_code == 200

        async with factory() as session:
            updated_evt = await session.get(AmsEventQueue, slot4_evt_id)
            assert updated_evt is not None
            assert updated_evt.matched_item_id is not None
            created_item = await session.get(Item, updated_evt.matched_item_id)
            assert created_item is not None
            attrs = created_item.attributes or {}
            assert attrs.get("vendor") == "Bambu Lab"
            assert attrs.get("material") == "PLA"
            assert attrs.get("material_label") == "PLA Basic"
            assert attrs.get("color_name") == "Jade White"
            assert attrs.get("color_hex") == "#FFFFFF"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_v2_catalog_hex_normalization_and_locale_match(tmp_path: Path, monkeypatch):
    """(a) 8-to-6 hex normalization & match in bambu_lab_filaments-v2.json (en + de)."""
    from plugins.filament.schema import lookup_bambu_filament_color, normalize_hex

    assert normalize_hex("BC0900FF") == "#BC0900"
    assert normalize_hex("c12e1fff") == "#C12E1F"

    name_en, matched_en = lookup_bambu_filament_color(
        material="PLA",
        sub_brand="PLA Basic",
        color_hex="C12E1FFF",
        locale="en",
    )
    assert matched_en is True
    assert name_en == "Red"

    name_de, matched_de = lookup_bambu_filament_color(
        material="PLA",
        sub_brand="Bambu Lab PLA Basic",
        color_hex="C12E1FFF",
        locale="de",
    )
    assert matched_de is True
    assert name_de == "Rot"


@pytest.mark.asyncio
async def test_bambu_unknown_color_fallback_to_hex_and_full_metadata_create(tmp_path: Path, monkeypatch):
    """(b) & (d) Unknown Bambu color falls back to #RRGGBB; Create Spool copies all MQTT fields to Item.attributes."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        real_payload = {
            "print": {
                "gcode_state": "IDLE",
                "ams": {
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "0",
                                    "tag_uid": "E57F8BE600000100",
                                    "tray_uuid": "42A1B2C3D4E5F600",
                                    "tray_id_name": "G02-R0",
                                    "tray_info_idx": "GFG02",
                                    "tray_type": "PETG",
                                    "tray_sub_brands": "PETG HF",
                                    "tray_color": "123456FF",
                                    "tray_diameter": "1.75",
                                    "tray_weight": "1000",
                                    "total_len": "330000",
                                    "remain": 62,
                                    "nozzle_temp_min": "230",
                                    "nozzle_temp_max": "260",
                                    "bed_temp": "70",
                                    "drying_temp": "65",
                                    "drying_time": "8",
                                }
                            ],
                        }
                    ]
                },
            }
        }

        async with factory() as session:
            snapshot = await BambuService.process_event(
                session, real_payload, debounce_seconds=0.0, locale="de"
            )
            slot1 = snapshot.slots[0]
            assert slot1.has_rfid is True
            assert slot1.rfid_uid == "E57F8BE600000100"
            assert slot1.vendor == "Bambu Lab"
            assert slot1.material == "PETG"
            assert slot1.material_label == "PETG HF"
            assert slot1.color_hex == "#123456"
            assert slot1.color_name == "#123456"
            assert slot1.color_is_fallback is True
            assert slot1.estimated_remaining_g == 620.0
            assert slot1.nozzle_temp_min == 230
            assert slot1.nozzle_temp_max == 260
            assert slot1.bed_temp == 70
            assert slot1.drying_temp == 65
            assert slot1.drying_time == 8

            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            evt_id = evt.id
            assert evt.color_name == "#123456"
            assert (evt.metadata_json or {}).get("drying_temp") == 65
            assert (evt.metadata_json or {}).get("drying_time") == 8
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90"},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            cap_resp = await client.get("/inventory?domain=filament")
            assert cap_resp.status_code == 200
            assert "Bambu Lab PETG HF" in cap_resp.text
            assert "#123456" in cap_resp.text
            assert "230–260 °C" in cap_resp.text
            assert "65 °C/8h" in cap_resp.text
            assert "RFID: E57F8BE600000100" in cap_resp.text

            create_resp = await client.post(
                f"/admin/integrations/bambu/queue/{evt_id}/create",
                data={"color_name": "Crimson Red"},
                headers={"HX-Request": "true"},
            )
            assert create_resp.status_code == 200

        async with factory() as session:
            updated_evt = await session.get(AmsEventQueue, evt_id)
            assert updated_evt is not None and updated_evt.matched_item_id is not None
            item = await session.get(Item, updated_evt.matched_item_id)
            assert item is not None
            attrs = item.attributes or {}
            assert attrs.get("brand") == "Bambu Lab"
            assert attrs.get("material") == "PETG"
            assert attrs.get("sub_brand") == "PETG HF"
            assert attrs.get("color_name") == "Crimson Red"
            assert attrs.get("color_hex") == "#123456"
            assert attrs.get("rfid_uid") == "E57F8BE600000100"
            assert attrs.get("tray_uuid") == "42A1B2C3D4E5F600"
            assert attrs.get("tray_id_name") == "G02-R0"
            assert attrs.get("diameter_mm") == 1.75
            assert attrs.get("nominal_weight_g") == 1000.0
            assert attrs.get("total_len_mm") == 330000.0
            assert attrs.get("remain_pct") == 62
            assert attrs.get("net_weight_g") == 620.0
            assert attrs.get("nozzle_temp_min") == 230
            assert attrs.get("nozzle_temp_max") == 260
            assert attrs.get("bed_temp") == 70
            assert attrs.get("drying_temp") == 65
            assert attrs.get("drying_time") == 8
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_third_party_spool_no_auto_create_and_suggestion_only(tmp_path: Path, monkeypatch):
    """(c) Third-party spool (tag_uid all zeros) must NEVER auto-create even in auto_create mode."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.unknown_spool_mode": "auto_create"},
                user_id=1,
            )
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
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFL99",
                                        "tray_type": "PLA",
                                        "tray_color": "00AE42FF",
                                        "remain": 80,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            snapshot = await BambuService.process_event(session, payload, debounce_seconds=0.0)
            slot1 = snapshot.slots[0]
            assert slot1.has_rfid is False
            assert slot1.rfid_uid == ""
            assert slot1.matched_item_id is None
            assert slot1.vendor == ""
            assert slot1.suggested_vendor == "Generic"
            assert slot1.suggested_material_label == "PLA"
            assert slot1.suggested_color_name == "Bambu Green"

            items = (
                await session.execute(select(Item).where(Item.plugin_type == "filament"))
            ).scalars().all()
            assert len(items) == 0

            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            assert evt.status == "pending"
            assert evt.rfid_uid is None
            assert (evt.metadata_json or {}).get("suggested_vendor") == "Generic"
            assert (evt.metadata_json or {}).get("suggested_color_name") == "Bambu Green"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_queue_upsert_refreshes_fallback_color_and_preserves_user_color(tmp_path: Path, monkeypatch):
    """Upsert replaces old fallback names ('White'/'Rot') with bambu_lab_filaments-v2.json ('Jade White'), but preserves user-set names."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            # 1. Seed an old pending RFID entry with generic fallback "White"
            old_rfid = AmsEventQueue(
                printer_id="default",
                slot_index=1,
                last_printer_id="default",
                last_slot_index=1,
                rfid_uid="AABBCCDDEE01",
                material="PLA",
                material_label="PLA",
                color_hex="#FFFFFF",
                color_name="White",
                vendor=None,
                status="pending",
                seen_count=1,
                metadata_json={"color_is_fallback": True},
            )
            # 2. Seed another pending RFID entry with generic fallback "Rot" (without color_is_fallback flag)
            old_rot = AmsEventQueue(
                printer_id="default",
                slot_index=2,
                last_printer_id="default",
                last_slot_index=2,
                rfid_uid="AABBCCDDEE02",
                material="PLA",
                material_label="PLA",
                color_hex="#FFFFFF",
                color_name="Rot",
                vendor="Bambu Lab",
                status="pending",
                seen_count=1,
            )
            # 3. Seed a pending RFID entry with an explicitly user-set color name
            user_custom = AmsEventQueue(
                printer_id="default",
                slot_index=3,
                last_printer_id="default",
                last_slot_index=3,
                rfid_uid="AABBCCDDEE03",
                material="PLA",
                material_label="PLA Basic",
                color_hex="#FFFFFF",
                color_name="Custom Studio White",
                vendor="Bambu Lab",
                status="pending",
                seen_count=1,
                metadata_json={"color_name_user_set": True, "color_is_fallback": False},
            )
            session.add_all([old_rfid, old_rot, user_custom])
            await session.commit()

            # Re-see entry 1 via BambuService.process_event (PLA Basic #FFFFFF)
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
                                        "tag_uid": "AABBCCDDEE01",
                                        "tray_info_idx": "GFA00",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_type": "PLA",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 90,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0)
            await session.refresh(old_rfid)
            assert old_rfid.seen_count == 2
            assert old_rfid.color_name == "Jade White"
            assert old_rfid.material_label == "PLA Basic"
            assert old_rfid.vendor == "Bambu Lab"
            assert (old_rfid.metadata_json or {}).get("color_is_fallback") is False

            # Re-see entry 2 directly via handle_unknown_spool even with fallback "Rot"
            updated_rot, _ = await AmsSyncService.handle_unknown_spool(
                session,
                printer_id="default",
                slot_index=2,
                rfid_uid="AABBCCDDEE02",
                material="PLA",
                material_label="PLA Basic",
                color_hex="#FFFFFF",
                color_name="Rot",
                vendor="Bambu Lab",
                spool_capacity_g=1000.0,
                consumed_g=0.0,
                mode="review_queue",
                user_id=1,
            )
            assert updated_rot.seen_count == 2
            assert updated_rot.color_name == "Jade White"

            # Re-see entry 3: user-set color name must NOT be overwritten
            updated_custom, _ = await AmsSyncService.handle_unknown_spool(
                session,
                printer_id="default",
                slot_index=3,
                rfid_uid="AABBCCDDEE03",
                material="PLA",
                material_label="PLA Basic",
                color_hex="#FFFFFF",
                color_name="Jade White",
                vendor="Bambu Lab",
                spool_capacity_g=1000.0,
                consumed_g=0.0,
                mode="review_queue",
                user_id=1,
            )
            assert updated_custom.seen_count == 2
            assert updated_custom.color_name == "Custom Studio White"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_ui_import_spool_and_rfid_link_toggle(tmp_path: Path, monkeypatch):
    """AMS Overview & Queue show 'Import Spool', 'New RFID' badge, and hide Link dropdown behind toggle only for RFID spools."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            session.add(
                Item(
                    name="Existing Prusament PLA",
                    plugin_type="filament",
                    attributes={"material": "PLA", "color_hex": "#112233"},
                )
            )
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.90",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )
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
                                        "tag_uid": "112233445566",
                                        "tray_info_idx": "GFA00",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_type": "PLA",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 100,
                                    },
                                    {
                                        "id": "1",
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFL99",
                                        "tray_type": "PETG",
                                        "tray_color": "114488FF",
                                        "remain": 75,
                                    },
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0)
            await session.commit()

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament")
            assert resp.status_code == 200
            html = resp.text
            assert "Create Spool" not in html
            assert "Import" in html
            assert "Link existing…" in html
            # Both unknown slots hide Link existing… behind the … menu & toggle
            assert 'data-testid="ams-slot-link-toggle-1"' in html
            assert 'data-testid="ams-slot-link-toggle-2"' in html
            assert 'id="ams-slot-link-item-2"' in html
            # Queue tab shows pending spools with status badge
            assert 'data-testid="ams-event-queue-card"' in html
            assert 'data-testid="ams-event-queue-table"' in html
            assert "eingelegt" in html
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html
            assert "Erweiterte Optionen" in html
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_v2_3_alt_hex_lookup_and_preserves_reported_color_hex(tmp_path: Path, monkeypatch):
    """Verify v2_3 catalog: (a) color_hex match, (b) alt_hex match, (c) reported hex preserved, (d) empty alt_hex."""
    from plugins.filament.schema import load_bambu_filaments_v2, lookup_bambu_filament_color

    catalog = load_bambu_filaments_v2()
    assert len(catalog) > 0
    # (d) Entries with empty alt_hex: [] are loaded cleanly as empty tuple
    assert any(e["material"] == "PLA Basic" and e["color_hex"] == "#FFFFFF" and e["alt_hex"] == () for e in catalog)

    # (a) Primary color_hex match still works
    name_pla, matched_pla = lookup_bambu_filament_color(
        material="PLA",
        sub_brand="PLA Basic",
        color_hex="#FFFFFF",
        locale="en",
    )
    assert matched_pla is True
    assert name_pla == "Jade White"

    # (b) alt_hex match works with 8-char / lowercase / missing-# normalization
    for raw_hex in ("BC0900FF", "bc0900ff", "#bc0900", "bc0900"):
        name_en, matched_en = lookup_bambu_filament_color(
            material="PETG",
            sub_brand="PETG HF",
            color_hex=raw_hex,
            locale="en",
        )
        assert matched_en is True
        assert name_en == "Red"

        name_de, matched_de = lookup_bambu_filament_color(
            material="PETG",
            sub_brand="Bambu Lab PETG HF",
            color_hex=raw_hex,
            locale="de",
        )
        assert matched_de is True
        assert name_de == "Rot"

    # (c) Reported tray_color (#BC0900) is preserved in AmsEventQueue and Import Spool (not overwritten by #EB3A3A)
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
                                    "tag_uid": "AA11BB22CC33DD44",
                                    "tray_info_idx": "GFG02",
                                    "tray_type": "PETG",
                                    "tray_sub_brands": "PETG HF",
                                    "tray_color": "BC0900FF",
                                    "remain": 80,
                                }
                            ],
                        }
                    ]
                },
            }
        }
        async with factory() as session:
            snapshot = await BambuService.process_event(
                session, payload, debounce_seconds=0.0, locale="de"
            )
            slot1 = snapshot.slots[0]
            assert slot1.color_name == "Rot"
            assert slot1.color_hex == "#BC0900"
            assert slot1.color_is_fallback is False

            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            evt_id = evt.id
            assert evt.color_name == "Rot"
            assert evt.color_hex == "#BC0900"

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            create_resp = await client.post(
                f"/admin/integrations/bambu/queue/{evt_id}/create",
                data={},
                headers={"HX-Request": "true"},
            )
            assert create_resp.status_code == 200

        async with factory() as session:
            updated_evt = await session.get(AmsEventQueue, evt_id)
            assert updated_evt is not None and updated_evt.matched_item_id is not None
            item = await session.get(Item, updated_evt.matched_item_id)
            assert item is not None
            attrs = item.attributes or {}
            assert attrs.get("color_name") == "Rot"
            assert attrs.get("color_hex") == "#BC0900"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_queue_upsert_color_refresh_and_full_item_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Queue upsert updates stale color_name; Import Spool persists all RFID/drying/bed/category fields and renders on /items/{id}."""
    from app.models import Category

    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # 1. Seed an existing pending queue entry with old generic color "White"
        async with factory() as session:
            pla_cat = (
                await session.execute(
                    select(Category).where(Category.slug == "filament.pla")
                )
            ).scalar_one_or_none()
            if pla_cat is None:
                pla_cat = Category(
                    plugin_type="filament",
                    slug="filament.pla",
                    name_en="PLA",
                    name_de="PLA",
                    aliases=["PLA"],
                    is_system=True,
                )
                session.add(pla_cat)
                await session.flush()
            expected_cat_id = pla_cat.id

            stale_evt = AmsEventQueue(
                printer_id="00M09A3B0500378",
                slot_index=1,
                last_printer_id="00M09A3B0500378",
                last_slot_index=1,
                rfid_uid="CE60769D00000100",
                material="PLA",
                material_label="PLA Basic",
                color_hex="#FFFFFF",
                color_name="White",
                vendor="Bambu Lab",
                event_type="unknown_spool",
                status="pending",
                seen_count=1,
                metadata_json={"color_is_fallback": False},
            )
            session.add(stale_evt)
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90"},
                user_id=1,
            )
            await session.commit()

        # 2. Re-see the same RFID spool with 70% remain, bed_temp, drying_temp/time -> upsert updates to "Jade White"
        payload = {
            "print": {
                "gcode_state": "IDLE",
                "serial": "00M09A3B0500378",
                "ams": {
                    "ams": [
                        {
                            "id": "0",
                            "tray": [
                                {
                                    "id": "0",
                                    "tag_uid": "CE60769D00000100",
                                    "tray_type": "PLA",
                                    "tray_sub_brands": "Bambu Lab PLA Basic",
                                    "tray_info_idx": "GFA00",
                                    "tray_color": "FFFFFFFF",
                                    "tray_diameter": "1.75",
                                    "tray_weight": "1000",
                                    "remain": 70,
                                    "nozzle_temp_min": "190",
                                    "nozzle_temp_max": "230",
                                    "bed_temp": "55",
                                    "drying_temp": "55",
                                    "drying_time": "8",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        async with factory() as session:
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            assert evt.seen_count == 2
            assert evt.color_name == "Jade White"
            evt_id = evt.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Verify /inventory?domain=filament renders AMS-A with positive ~700 / 1000 g (70%) and Jade White
            inv_resp = await client.get("/inventory?domain=filament")
            assert inv_resp.status_code == 200
            assert "AMS-A" in inv_resp.text
            assert "Jade White" in inv_resp.text
            assert "-700 g" not in inv_resp.text
            assert "700 / 1000 g" in inv_resp.text
            assert "70%" in inv_resp.text

            # Verify /items/capture?domain=filament has no Bambu AMS sub-tab, but shows the compact banner
            cap_resp = await client.get("/items/capture?domain=filament")
            assert cap_resp.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_resp.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_resp.text
            assert "/inventory?domain=filament" in cap_resp.text

            # Import spool from queue with source=inventory
            create_resp = await client.post(
                f"/admin/integrations/bambu/queue/{evt_id}/create?source=inventory",
                data={},
                headers={"HX-Request": "true"},
            )
            assert create_resp.status_code == 200
            assert 'id="capture-ams-panel"' in create_resp.text

        # Verify all attributes & category_id in DB
        async with factory() as session:
            updated_evt = await session.get(AmsEventQueue, evt_id)
            assert updated_evt is not None and updated_evt.matched_item_id is not None
            item_id = updated_evt.matched_item_id
            item = await session.get(Item, item_id)
            assert item is not None
            assert item.category_id == expected_cat_id
            attrs = item.attributes or {}
            assert attrs.get("rfid_uid") == "CE60769D00000100"
            assert attrs.get("temp_nozzle") == "190-230"
            assert attrs.get("temp_bed") == "55"
            assert attrs.get("drying_temp_c") == 55
            assert attrs.get("drying_time_h") == 8
            assert attrs.get("spool_weight_g") == 1000.0
            assert attrs.get("net_weight_g") == 700.0

        # Verify /items/{id} renders RFID / Tag UID, Drying (°C / h), and AMS Slot
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            detail_resp = await client.get(f"/items/{item_id}")
            assert detail_resp.status_code == 200
            assert "CE60769D00000100" in detail_resp.text
            assert "55 °C / 8h" in detail_resp.text
            assert "Slot 1" in detail_resp.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_gating_disabled_vs_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify bambu_ams_enabled=False hides all AMS/Queue/Banner UI and bambu_ams_enabled=True renders filtered AMS-A + Queue + Banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        # Seed a pending unloaded spool event + an active AMS snapshot with a different RFID
        async with factory() as session:
            session.add(
                AmsEventQueue(
                    printer_id="01P00A39120001",
                    slot_index=4,
                    last_printer_id="01P00A39120001",
                    last_slot_index=4,
                    rfid_uid="UNLOADED998877",
                    material="PETG",
                    material_label="Bambu PETG HF",
                    color_hex="#114488",
                    color_name="Dark Blue",
                    vendor="Bambu Lab",
                    event_type="unknown_spool",
                    status="pending",
                    seen_count=2,
                    metadata_json={"nominal_weight_g": 1000, "remain_pct": 65},
                )
            )
            await SettingsService.update_many(
                session,
                {"bambu.enabled": False, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled (enabled=False, host="")
            inv_off = await client.get("/inventory?domain=filament")
            assert inv_off.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_off.text
            assert 'data-testid="ams-overview-card"' not in inv_off.text
            assert 'data-testid="ams-event-queue-card"' not in inv_off.text

            cap_off = await client.get("/items/capture?domain=filament")
            assert cap_off.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_off.text
            assert 'data-testid="capture-ams-pending-banner"' not in cap_off.text

        # 2. Still disabled when enabled=True but host is empty
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": ""},
                user_id=1,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_no_host = await client.get("/inventory?domain=filament")
            assert inv_no_host.status_code == 200
            assert 'data-testid="capture-ams-panel"' not in inv_no_host.text
            cap_no_host = await client.get("/items/capture?domain=filament")
            assert cap_no_host.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap_no_host.text

        # 3. Enabled (enabled=True and host set) + process an active slot event
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {"bambu.enabled": True, "bambu.host": "192.168.1.90", "bambu.unknown_spool_mode": "review_queue"},
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "01P00A39120001",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "AABBCCDD11223344",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_info_idx": "GFA00",
                                        "tray_color": "FFFFFFFF",
                                        "remain": 80,
                                        "tray_weight": "1000",
                                        "nozzle_temp_min": "190",
                                        "nozzle_temp_max": "230",
                                        "bed_temp": "55",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_on = await client.get("/inventory?domain=filament")
            assert inv_on.status_code == 200
            html_on = inv_on.text
            assert 'data-testid="capture-ams-panel"' in html_on
            assert "AMS-A" in html_on
            assert 'data-testid="ams-slots-grid"' in html_on
            assert 'data-testid="ams-event-queue-card"' in html_on
            assert 'data-testid="ams-event-queue-table"' in html_on
            # Unloaded spool and inserted spool are both in Queue with status badges
            assert "Dark Blue" in html_on
            assert "AABBCCDD11223344" in html_on
            assert "entnommen" in html_on
            assert "eingelegt" in html_on
            # Drawer has collapsed Erweiterte Optionen
            assert 'data-testid="ams-drawer-advanced-options"' in html_on
            assert '<details class="ams-drawer-advanced" data-testid="ams-drawer-advanced-options" open' not in html_on

            # Capture page has no sub-tab, but shows the compact banner
            cap_on = await client.get("/items/capture?domain=filament")
            assert cap_on.status_code == 200
            assert 'data-testid="filament-subtab-ams"' not in cap_on.text
            assert 'data-testid="capture-ams-pending-banner"' in cap_on.text
            assert 'href="/inventory?domain=filament"' in cap_on.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_slot_import_updates_snapshot_prevents_double_import_and_keeps_drawer_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify slot Import updates snapshot+queue atomically, triggers table refresh, prevents double-import, and keeps drawer hidden."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.50",
                    "bambu.serial": "01P00A39120001",
                },
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "1",
                                        "tag_uid": "AA22BB33CC44",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_color": "00AE42FF",
                                        "tray_uuid": "SLOT2RFID0001",
                                        "remain": 70,
                                        "tray_weight": "1000",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            initial_resp = await client.get("/inventory?domain=filament")
            assert initial_resp.status_code == 200
            assert 'hx-disabled-elt="find button[type=\'submit\']"' in initial_resp.text
            assert 'data-testid="ams-slot-import-btn-2"' in initial_resp.text

            headers = {"HX-Request": "true", "HX-Target": "capture-ams-panel"}
            resp = await client.post(
                "/admin/integrations/bambu/slots/2/create?source=inventory",
                data={"initial_weight_g": "700"},
                headers=headers,
            )
            assert resp.status_code == 200
            assert resp.headers.get("HX-Trigger") == "beakerItemUpdated"
            html = resp.text

            # Drawer stays hidden across HTMX settle
            assert 'id="ams-slot-details-drawer"' in html
            assert 'x-show="Boolean(activeDetailSlot)"' in html
            assert 'style="display: none;"' in html
            assert 'hx-disabled-elt="this"' in html

            # Slot 2 immediately shows In Inventory + item id instead of Import button
            assert 'data-testid="ams-slot-import-btn-2"' not in html
            assert "In Inventory ↗" in html

            # Double-click / second Import must NOT create a duplicate Item
            resp2 = await client.post(
                "/admin/integrations/bambu/slots/2/create?source=inventory",
                data={"initial_weight_g": "700"},
                headers=headers,
            )
            assert resp2.status_code == 200

        async with factory() as session:
            items = (
                await session.execute(select(Item).where(Item.plugin_type == "filament"))
            ).scalars().all()
            assert len(items) == 1
            created_item = items[0]

            evts = (await session.execute(select(AmsEventQueue))).scalars().all()
            assert len(evts) == 1
            assert evts[0].status == "processed"
            assert evts[0].matched_item_id == created_item.id

        # Full page reload shows the same consistent state
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            reload_resp = await client.get("/inventory?domain=filament")
            assert reload_resp.status_code == 200
            assert 'data-testid="ams-slot-import-btn-2"' not in reload_resp.text
            assert f"#{created_item.id}" in reload_resp.text
            assert "In Inventory ↗" in reload_resp.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_hierarchical_location_creation_and_multi_ams_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(a) New AMS sync creates an AMS parent container + 4 child slots with parent_id and isolates multi-printer/multi-AMS."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A123456",
                access_code="12345678",
                tls=True,
                unknown_spool_mode="queue_confirm",
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {"id": "0", "tray": []},
                            {"id": "1", "tray": []},
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload)
            await session.commit()

            ams_a = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-00m09a123456")
                )
            ).scalar_one()
            assert ams_a.parent_id is None
            assert ams_a.custom_type_label == "AMS"
            assert ams_a.hierarchy_type.value == "cabinet"

            ams_a_slots = list(
                (
                    await session.execute(
                        select(StorageLocation)
                        .where(StorageLocation.parent_id == ams_a.id)
                        .order_by(StorageLocation.code.asc())
                    )
                ).scalars()
            )
            assert [s.name for s in ams_a_slots] == [
                "AMS Slot 1",
                "AMS Slot 2",
                "AMS Slot 3",
                "AMS Slot 4",
            ]
            assert [s.code for s in ams_a_slots] == [
                "bambu-ams-00m09a123456-slot-1",
                "bambu-ams-00m09a123456-slot-2",
                "bambu-ams-00m09a123456-slot-3",
                "bambu-ams-00m09a123456-slot-4",
            ]
            assert all(s.custom_type_label == "AMS Slot" for s in ams_a_slots)
            assert all(s.hierarchy_type.value == "bin" for s in ams_a_slots)

            ams_b = (
                await session.execute(
                    select(StorageLocation).where(
                        StorageLocation.code == "bambu-ams-00m09a123456-ams-1"
                    )
                )
            ).scalar_one()
            assert ams_b.parent_id is None
            ams_b_slots = list(
                (
                    await session.execute(
                        select(StorageLocation)
                        .where(StorageLocation.parent_id == ams_b.id)
                        .order_by(StorageLocation.code.asc())
                    )
                ).scalars()
            )
            assert len(ams_b_slots) == 4
            assert ams_b_slots[0].code == "bambu-ams-00m09a123456-ams-1-slot-1"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_legacy_flat_slots_migration_preserves_ids_stocks_and_qr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(b) Legacy flat bambu-ams-slot-1..4 locations are migrated under AMS parent without duplicates or data loss."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A999000",
                access_code="12345678",
                tls=True,
                unknown_spool_mode="queue_confirm",
            )
            legacy_ids: dict[int, int] = {}
            for idx in range(1, 5):
                loc = StorageLocation(
                    name=f"Bambu AMS Slot {idx}",
                    code=f"bambu-ams-slot-{idx}",
                    parent_id=None,
                    custom_type_label="AMS Slot",
                )
                session.add(loc)
                await session.flush()
                assert loc.id is not None
                legacy_ids[idx] = loc.id

            spool = await InventoryService.create_item(
                session,
                user_id=1,
                name="Bambu PLA Basic Blue",
                plugin_type="filament",
                unit="g",
                initial_quantity=850.0,
                storage_location_id=legacy_ids[2],
                attributes={
                    "material": "PLA",
                    "rfid_uid": "CAFEBABE0002",
                    "net_weight_g": 850.0,
                },
            )
            assert spool.id is not None
            await session.commit()

            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "1",
                                        "tag_uid": "CAFEBABE0002",
                                        "tray_type": "PLA",
                                        "tray_color": "0000FFFF",
                                        "remain": 85,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload)
            # Second sync must be idempotent
            await BambuService.process_event(session, payload)
            await session.commit()

            ams_parent = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-00m09a999000")
                )
            ).scalar_one()
            all_locs = list((await session.execute(select(StorageLocation))).scalars())
            # Exactly 1 parent + 4 migrated slots (no duplicates)
            assert len(all_locs) == 5

            for idx in range(1, 5):
                migrated = await session.get(StorageLocation, legacy_ids[idx])
                assert migrated is not None
                assert migrated.id == legacy_ids[idx]
                assert migrated.parent_id == ams_parent.id
                assert migrated.code == f"bambu-ams-00m09a999000-slot-{idx}"
                assert migrated.name == f"AMS Slot {idx}"

            stock = (
                await session.execute(select(ItemStock).where(ItemStock.item_id == spool.id))
            ).scalar_one()
            assert stock.storage_location_id == legacy_ids[2]
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_parent_manual_reparent_preserved_across_syncs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(c) Manually re-parenting the AMS container under a room (e.g. Dadcave) is preserved on subsequent syncs."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A777888",
                access_code="12345678",
                tls=True,
                unknown_spool_mode="queue_confirm",
            )
            dadcave = await InventoryService.create_location(
                session,
                name="Dadcave",
                hierarchy_type="room",
            )
            assert dadcave.id is not None

            payload = {"print": {"gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "tray": []}]}}}
            await BambuService.process_event(session, payload)

            ams_parent = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-00m09a777888")
                )
            ).scalar_one()
            assert ams_parent.id is not None

            # Simulate user moving AMS container under Dadcave via InventoryService
            await InventoryService.update_location(
                session,
                location_id=ams_parent.id,
                name=ams_parent.name,
                parent_id=dadcave.id,
            )
            await session.commit()

            # Re-sync must NOT overwrite ams_parent.parent_id
            await BambuService.process_event(session, payload)
            await session.commit()

            refreshed = await session.get(StorageLocation, ams_parent.id)
            assert refreshed is not None
            assert refreshed.parent_id == dadcave.id
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_ui_polish_header_sync_badges_and_printer_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """AMS view renders compact Sync in unit header, A1..A4 badges, and friendly/short printer label."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A3B0500378",
                access_code="12345678",
                tls=True,
            )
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
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "PLA Basic",
                                        "tray_color": "00AE42FF",
                                        "remain": 80,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload)
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament&tab=ams")
            assert resp.status_code == 200
            html = resp.text
            # Shortened serial in chip, full serial in tooltip
            assert "00M0…0378" in html
            assert 'title="00M09A3B0500378"' in html
            # Compact Sync button in unit header with stopPropagation, no Poll AMS Now in toolbar
            assert 'data-testid="ams-poll-now-btn-00M09A3B0500378_ams_0"' in html
            assert '@click.stop="activeDetailSlot = null"' in html
            assert "<span>Poll AMS Now</span>" not in html
            # Slot badges show A1..A4 without "· Slot"
            assert '<span class="mono ams-slot-badge">A1</span>' in html
            assert '<span class="mono ams-slot-badge">A2</span>' in html
            assert "A1 · Slot 1" not in html

        # Now configure a friendly printer name
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A3B0500378",
                printer_name="X1C Werkstatt",
                tls=True,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp2 = await client.get("/inventory?domain=filament&tab=ams")
            assert resp2.status_code == 200
            html2 = resp2.text
            assert "X1C Werkstatt" in html2
            assert 'title="X1C Werkstatt · 00M09A3B0500378"' in html2
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_ams_queue_view_polish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Queue view shows friendly printer name (or shortened serial) + compact slot code, larger dot, and compact Import button."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A3B0500378",
                printer_name="",
                tls=True,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "3",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "Bambu PLA Basic",
                                        "tray_color": "00AE42FF",
                                        "tray_uuid": "QUEUEPOLISH0004",
                                        "remain": 75,
                                        "tray_weight": "1000",
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0, locale="en")
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament&tab=queue")
            assert resp.status_code == 200
            html = resp.text
            queue_table = html.split('data-testid="ams-event-queue-table"', 1)[1].split("</table>", 1)[0]
            assert "00M0…0378 · AMS-A · A4" in queue_table
            assert 'title="00M09A3B0500378"' in queue_table
            assert "AMS-A · Slot 4" not in queue_table
            assert "ams-queue-color-dot" in queue_table
            assert "ams-queue-import-btn" in queue_table
            assert "ams-queue-ignore-btn" in queue_table
            assert "ams-queue-spool-trigger-" in queue_table
            assert "ams-queue-details-btn" not in queue_table
            assert "ams-slot-more-btn" not in queue_table
            assert "showDetails" not in queue_table
            assert "menuOpen" not in queue_table
            assert "+ Import" not in queue_table

        async with factory() as session:
            await SettingsService.save_bambu_settings(
                session,
                enabled=True,
                host="192.168.1.50",
                port=8883,
                serial="00M09A3B0500378",
                printer_name="X1C-Werkbank",
                tls=True,
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp2 = await client.get("/inventory?domain=filament&tab=queue")
            assert resp2.status_code == 200
            html2 = resp2.text
            assert "X1C-Werkbank · AMS-A · A4" in html2
            assert 'title="X1C-Werkbank · 00M09A3B0500378"' in html2
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ams_and_queue_resolve_tray_info_and_honest_manual_unknowns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(a) AMS & Queue resolve tray_info_idx via BBL cache (GFSNL07 -> SUNLU) and show Unknown / ? for unknown Manual spools."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        cache_file = tmp_path / "bambu_tray_info_idx.json"
        cache_file.write_text(
            json.dumps(
                {
                    "profiles": {
                        "GFSNL07": {
                            "vendor": "SUNLU",
                            "profile_name": "SUNLU PLA+ 2.0",
                            "material": "PLA",
                        },
                        "GFG01": {
                            "vendor": "Bambu Lab",
                            "profile_name": "Bambu Lab PETG Matte",
                            "material": "PETG",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.50",
                    "bambu.serial": "01P00A123456",
                },
                user_id=1,
            )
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
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFSNL07",
                                        "tray_type": "PLA",
                                        "tray_color": "AF7933FF",
                                        "remain": 100,
                                    },
                                    {
                                        "id": "1",
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFUNKNOWN",
                                        "tray_type": "PETG",
                                        "tray_color": "112233FF",
                                        "remain": 100,
                                    },
                                ],
                            }
                        ]
                    },
                }
            }
            snapshot = await BambuService.process_event(session, payload, debounce_seconds=0.0)
            assert snapshot.slots[0].estimated_remaining_g is None
            assert snapshot.slots[1].estimated_remaining_g is None
            assert snapshot.slots[1].suggested_vendor == ""

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament")
            assert resp.status_code == 200
            html = resp.text

            # Slot A1: GFSNL07 resolved via cache -> SUNLU PLA+ 2.0 + SUNLU + ?
            assert "SUNLU PLA+ 2.0" in html
            assert '<div class="ams-slot-brand">SUNLU</div>' in html

            # Slot A2: unknown Manual spool -> PETG + Unknown (not Bambu Lab) + ?
            assert '<div class="ams-slot-brand">Unknown</div>' in html
            assert "1000 g" not in html

            # Queue tab also resolves SUNLU & Unknown
            q_resp = await client.get("/inventory?domain=filament&tab=queue")
            assert q_resp.status_code == 200
            q_html = q_resp.text
            assert "SUNLU PLA+ 2.0" in q_html
            assert "· SUNLU" in q_html
            assert "· Unknown" in q_html
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_manual_spool_import_redirects_to_prefilled_capture_without_db_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(b) Manual spool Import creates NO DB item directly, and redirects/links to prefilled capture mask."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        cache_file = tmp_path / "bambu_tray_info_idx.json"
        cache_file.write_text(
            json.dumps(
                {
                    "profiles": {
                        "GFSNL07": {
                            "vendor": "SUNLU",
                            "profile_name": "SUNLU PLA+ 2.0",
                            "material": "PLA",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.50",
                    "bambu.serial": "01P00A123456",
                },
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "1",
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFSNL07",
                                        "tray_type": "PLA",
                                        "tray_color": "AF7933FF",
                                        "remain": 100,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0)
            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            evt_id = evt.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. UI renders an <a href="/items/capture?domain=filament&..."> link for Manual slot
            inv = await client.get("/inventory?domain=filament")
            assert inv.status_code == 200
            assert "/items/capture?domain=filament" in inv.text
            assert "brand=SUNLU" in inv.text
            assert "material=PLA" in inv.text
            assert "color_hex=%23AF7933" in inv.text

            # 2. Direct POST to slot/create for Manual spool creates NO item and redirects
            slot_post = await client.post(
                "/admin/integrations/bambu/slots/2/create?source=inventory&printer_id=01P00A123456",
                headers={"HX-Request": "true"},
            )
            assert slot_post.status_code == 200
            hx_redir = slot_post.headers.get("HX-Redirect", "")
            assert hx_redir.startswith("/items/capture?domain=filament")
            assert "brand=SUNLU" in hx_redir
            assert "material=PLA" in hx_redir
            assert "color_hex=%23AF7933" in hx_redir
            assert f"ams_queue_id={evt_id}" in hx_redir

            # 3. Direct POST to queue/create for Manual spool creates NO item and redirects
            q_post = await client.post(
                f"/admin/integrations/bambu/queue/{evt_id}/create",
                follow_redirects=False,
            )
            assert q_post.status_code == 303
            loc = q_post.headers.get("location", "")
            assert loc.startswith("/items/capture?domain=filament")
            assert "brand=SUNLU" in loc

            # 4. Opening the prefilled capture URL renders the prefilled fields
            cap = await client.get(hx_redir)
            assert cap.status_code == 200
            assert 'value="SUNLU"' in cap.text
            assert 'value="SUNLU PLA+ 2.0"' in cap.text
            assert '<option value="PLA" selected>' in cap.text
            assert 'data-initial-hex="#AF7933"' in cap.text
            assert f'name="ams_queue_id" :value="f.ams_queue_id" value="{evt_id}"' in cap.text

        async with factory() as session:
            items = (
                await session.execute(select(Item).where(Item.plugin_type == "filament"))
            ).scalars().all()
            assert len(items) == 0
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_manual_capture_save_links_ams_slot_and_processes_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(c) Saving from prefilled capture form links the spool to the AMS slot and marks queue processed."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.50",
                    "bambu.serial": "01P00A123456",
                },
                user_id=1,
            )
            payload = {
                "print": {
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "1",
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFSNL07",
                                        "tray_type": "PLA",
                                        "tray_color": "AF7933FF",
                                        "remain": 100,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            await BambuService.process_event(session, payload, debounce_seconds=0.0)
            evt = (await session.execute(select(AmsEventQueue))).scalar_one()
            evt_id = evt.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            save_resp = await client.post(
                "/items/capture/filament",
                data={
                    "name": "SUNLU PLA+ 2.0",
                    "brand": "SUNLU",
                    "material": "PLA",
                    "color_hex": "#AF7933",
                    "net_weight_g": "850",
                    "ams_printer_id": "01P00A123456",
                    "ams_slot_index": "2",
                    "ams_ams_id": "0",
                    "ams_queue_id": str(evt_id),
                },
                follow_redirects=False,
            )
            assert save_resp.status_code in (200, 303)

        async with factory() as session:
            items = (
                await session.execute(select(Item).where(Item.plugin_type == "filament"))
            ).scalars().all()
            assert len(items) == 1
            created = items[0]
            assert created.name == "SUNLU PLA+ 2.0"
            assert (created.attributes or {}).get("brand") == "SUNLU"
            assert (created.attributes or {}).get("color_hex") == "#AF7933"

            updated_evt = await session.get(AmsEventQueue, evt_id)
            assert updated_evt is not None
            assert updated_evt.status == "processed"
            assert updated_evt.matched_item_id == created.id

            snap = await BambuService.get_last_ams_snapshot(session, include_when_disabled=True)
            assert snap is not None
            slot2 = next(s for s in snap.slots if s.slot == 2)
            assert slot2.matched_item_id == created.id
            assert slot2.matched_item_name == "SUNLU PLA+ 2.0"
            assert (created.attributes or {}).get("net_weight_g") == 850.0
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_spool_swap_mapped_3rd_party_to_unknown_rfid_queues_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Swapping a mapped 3rd-party spool for an unknown Bambu RFID spool must NOT keep the old mapping."""
    from app.services.integrations.ams_sync_service import AmsSyncService

    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.90",
                    "bambu.serial": "00M09A3B0500378",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )
            sunlu = await InventoryService.create_item(
                session,
                name="SUNLU Wood PLA",
                user_id=1,
                plugin_type="filament",
                unit="g",
                initial_quantity=510.0,
                attributes={
                    "material": "PLA",
                    "brand": "Sunlu",
                    "color_name": "Oak",
                    "color_hex": "#A67B5B",
                    "net_weight_g": 510.0,
                },
            )
            await AmsSyncService.link_slot_to_item(
                session,
                printer_id="00M09A3B0500378",
                slot_index=3,
                ams_id=0,
                item_id=int(sunlu.id),  # type: ignore[arg-type]
                user_id=1,
            )

            # 1) Initial poll with Sunlu Wood PLA in slot 3 (id="2")
            payload_sunlu = {
                "print": {
                    "gcode_state": "FINISH",
                    "serial": "00M09A3B0500378",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "2",
                                        "tag_uid": "0000000000000000",
                                        "tray_info_idx": "GFL99",
                                        "tray_type": "PLA",
                                        "tray_color": "A67B5BFF",
                                        "remain": -1,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            snap1 = await BambuService.process_event(session, payload_sunlu, debounce_seconds=0.0)
            slot3_1 = next(s for s in snap1.slots if s.slot == 3)
            assert slot3_1.matched_item_id == sunlu.id

            # 2) Swap slot 3 to unknown Bambu Lab PLA Basic Black with RFID
            payload_bambu_black = {
                "print": {
                    "gcode_state": "FINISH",
                    "serial": "00M09A3B0500378",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "2",
                                        "tag_uid": "AABBCCDD00001122",
                                        "tray_info_idx": "GFA00",
                                        "tray_type": "PLA",
                                        "tray_sub_brands": "PLA Basic",
                                        "tray_color": "000000FF",
                                        "remain": 100,
                                    }
                                ],
                            }
                        ]
                    },
                }
            }
            snap2 = await BambuService.process_event(session, payload_bambu_black, debounce_seconds=0.0)
            slot3_2 = next(s for s in snap2.slots if s.slot == 3)
            assert slot3_2.matched_item_id is None
            assert slot3_2.rfid_uid == "AABBCCDD00001122"

            pending = await AmsSyncService.list_pending_events(session)
            unknown_evts = [e for e in pending if e.event_type == "unknown_spool"]
            removed_evts = [e for e in pending if e.event_type == "spool_removed"]
            assert len(unknown_evts) == 1
            assert unknown_evts[0].rfid_uid == "AABBCCDD00001122"
            assert len(removed_evts) == 1
            assert removed_evts[0].matched_item_id == sunlu.id

            # Stale slot mapping was cleared
            mappings = await AmsSyncService.get_slot_mappings(session)
            assert "00M09A3B0500378:0:3" not in mappings
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_spool_swap_3rd_party_to_3rd_party_and_ams_id_scoping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Swapping a 3rd-party spool for another 3rd-party spool invalidates mapping; ams_id scopes slots."""
    from app.services.integrations.ams_sync_service import AmsSyncService

    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.90",
                    "bambu.serial": "00M09A3B0500378",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )
            sunlu = await InventoryService.create_item(
                session,
                name="SUNLU Wood PLA",
                user_id=1,
                plugin_type="filament",
                unit="g",
                initial_quantity=500.0,
                attributes={"material": "PLA", "brand": "Sunlu", "color_hex": "#A67B5B", "net_weight_g": 500.0},
            )
            esun = await InventoryService.create_item(
                session,
                name="eSUN PETG Red",
                user_id=1,
                plugin_type="filament",
                unit="g",
                initial_quantity=700.0,
                attributes={"material": "PETG", "brand": "eSUN", "color_hex": "#FF0000", "net_weight_g": 700.0},
            )
            await AmsSyncService.link_slot_to_item(
                session,
                printer_id="00M09A3B0500378",
                slot_index=3,
                ams_id=0,
                item_id=int(sunlu.id),  # type: ignore[arg-type]
                user_id=1,
            )
            await AmsSyncService.link_slot_to_item(
                session,
                printer_id="00M09A3B0500378",
                slot_index=3,
                ams_id=1,
                item_id=int(esun.id),  # type: ignore[arg-type]
                user_id=1,
            )

            # Poll 1: AMS-A slot 3 has Sunlu, AMS-B slot 3 has eSUN
            payload1 = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "00M09A3B0500378",
                    "ams": {
                        "ams": [
                            {"id": "0", "tray": [{"id": "2", "tag_uid": "", "tray_type": "PLA", "tray_color": "A67B5BFF", "remain": -1}]},
                            {"id": "1", "tray": [{"id": "2", "tag_uid": "", "tray_type": "PETG", "tray_color": "FF0000FF", "remain": -1}]},
                        ]
                    },
                }
            }
            snap1 = await BambuService.process_event(session, payload1, debounce_seconds=0.0)
            a3 = next(s for s in snap1.slots if s.ams_id == 0 and s.slot == 3)
            b3 = next(s for s in snap1.slots if s.ams_id == 1 and s.slot == 3)
            assert a3.matched_item_id == sunlu.id
            assert b3.matched_item_id == esun.id

            # Poll 2: AMS-A slot 3 swapped to another 3rd-party spool (Blue ASA)
            payload2 = {
                "print": {
                    "gcode_state": "IDLE",
                    "serial": "00M09A3B0500378",
                    "ams": {
                        "ams": [
                            {"id": "0", "tray": [{"id": "2", "tag_uid": "", "tray_type": "ASA", "tray_color": "0000FFFF", "remain": -1}]},
                            {"id": "1", "tray": [{"id": "2", "tag_uid": "", "tray_type": "PETG", "tray_color": "FF0000FF", "remain": -1}]},
                        ]
                    },
                }
            }
            snap2 = await BambuService.process_event(session, payload2, debounce_seconds=0.0)
            a3_2 = next(s for s in snap2.slots if s.ams_id == 0 and s.slot == 3)
            b3_2 = next(s for s in snap2.slots if s.ams_id == 1 and s.slot == 3)
            assert a3_2.matched_item_id is None
            assert b3_2.matched_item_id == esun.id

            pending = await AmsSyncService.list_pending_events(session)
            assert any(e.event_type == "unknown_spool" and e.material == "ASA" for e in pending)
            assert any(e.event_type == "spool_removed" and e.matched_item_id == sunlu.id for e in pending)
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_removed_spool_relocate_and_default_location_suggestion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Removed spool suggests default_storage_location_id in Queue and relocates stock via /relocate."""
    from app.models import ItemStock, StorageLocation
    from app.services.integrations.ams_sync_service import AmsSyncService

    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.90",
                    "bambu.serial": "00M09A3B0500378",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )
            shelf = StorageLocation(name="Drybox A", code="DRY-A")
            cabinet = StorageLocation(name="Shelf B", code="SHF-B")
            session.add(shelf)
            session.add(cabinet)
            await session.flush()

            sunlu = await InventoryService.create_item(
                session,
                name="SUNLU Wood PLA",
                user_id=1,
                plugin_type="filament",
                unit="g",
                storage_location_id=shelf.id,
                initial_quantity=510.0,
                attributes={
                    "material": "PLA",
                    "brand": "Sunlu",
                    "color_hex": "#A67B5B",
                    "net_weight_g": 510.0,
                    "default_storage_location_id": cabinet.id,
                },
            )
            await AmsSyncService.link_slot_to_item(
                session,
                printer_id="00M09A3B0500378",
                slot_index=3,
                ams_id=0,
                item_id=int(sunlu.id),  # type: ignore[arg-type]
                user_id=1,
            )
            # Poll 1: in slot 3
            await BambuService.process_event(
                session,
                {
                    "print": {
                        "gcode_state": "IDLE",
                        "serial": "00M09A3B0500378",
                        "ams": {"ams": [{"id": "0", "tray": [{"id": "2", "tag_uid": "", "tray_type": "PLA", "tray_color": "A67B5BFF", "remain": -1}]}]},
                    }
                },
                debounce_seconds=0.0,
            )
            # Poll 2: slot 3 empty -> spool removed
            await BambuService.process_event(
                session,
                {
                    "print": {
                        "gcode_state": "IDLE",
                        "serial": "00M09A3B0500378",
                        "ams": {"ams": [{"id": "0", "tray": [{"id": "2", "remain": -1}]}]},
                    }
                },
                debounce_seconds=0.0,
            )
            removed = [
                e
                for e in await AmsSyncService.list_pending_events(session)
                if e.event_type == "spool_removed"
            ]
            assert len(removed) == 1
            evt_id = int(removed[0].id)  # type: ignore[arg-type]
            assert (removed[0].metadata_json or {}).get("suggested_location_id") == cabinet.id
            cabinet_id = int(cabinet.id)  # type: ignore[arg-type]
            sunlu_id = int(sunlu.id)  # type: ignore[arg-type]

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv_resp = await client.get("/inventory?domain=filament")
            assert inv_resp.status_code == 200
            assert f'data-testid="ams-queue-relocate-select-{evt_id}"' in inv_resp.text

            reloc_resp = await client.post(
                f"/admin/integrations/bambu/queue/{evt_id}/relocate?source=inventory",
                data={"storage_location_id": str(cabinet_id), "save_as_default": "true"},
                headers={"HX-Request": "true", "HX-Target": "capture-ams-panel"},
            )
            assert reloc_resp.status_code == 200

        async with factory() as session:
            evt_after = await session.get(AmsEventQueue, evt_id)
            assert evt_after is not None
            assert evt_after.status == "processed"
            stocks = (
                await session.execute(select(ItemStock).where(ItemStock.item_id == sunlu_id))
            ).scalars().all()
            assert len(stocks) == 1
            assert stocks[0].storage_location_id == cabinet_id
            assert stocks[0].quantity == 510.0
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bambu_default_storage_location_global_fallback_and_item_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Global bambu.default_storage_location_id is configurable and used as fallback; per-spool default is editable."""
    from app.models import StorageLocation
    from app.services.integrations.ams_sync_service import AmsSyncService

    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.90",
                    "bambu.serial": "00M09A3B0500378",
                    "bambu.unknown_spool_mode": "auto_create",
                },
                user_id=1,
            )
            global_loc = StorageLocation(name="Global Spool Rack", code="GLB-RACK")
            custom_loc = StorageLocation(name="Custom Drybox", code="CST-DRY")
            session.add(global_loc)
            session.add(custom_loc)
            await session.flush()
            global_loc_id = int(global_loc.id)  # type: ignore[arg-type]
            custom_loc_id = int(custom_loc.id)  # type: ignore[arg-type]
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1) Save global default storage location in Bambu polling settings
            save_cfg = await client.post(
                "/admin/settings/bambu/polling",
                data={
                    "poll_interval_seconds": "60",
                    "unknown_spool_mode": "auto_create",
                    "default_storage_location_id": str(global_loc_id),
                },
                follow_redirects=False,
            )
            assert save_cfg.status_code == 303

        async with factory() as session:
            cfg = await SettingsService.get_effective_bambu_config(session)
            assert cfg.default_storage_location_id == global_loc_id

            # 2) Auto-create spool in AMS slot 1 (no prev location, no per-spool default)
            snap1 = await BambuService.process_event(
                session,
                {
                    "print": {
                        "gcode_state": "IDLE",
                        "serial": "00M09A3B0500378",
                        "ams": {
                            "ams": [
                                {
                                    "id": "0",
                                    "tray": [
                                        {
                                            "id": "0",
                                            "tag_uid": "AAAABBBBCCCC1111",
                                            "tray_type": "PLA",
                                            "tray_color": "000000FF",
                                            "remain": 100,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                },
                debounce_seconds=0.0,
            )
            s1 = next(s for s in snap1.slots if s.slot == 1)
            assert s1.matched_item_id is not None
            spool_id = int(s1.matched_item_id)

            # 3) Remove spool -> should suggest global_loc_id
            await BambuService.process_event(
                session,
                {
                    "print": {
                        "gcode_state": "IDLE",
                        "serial": "00M09A3B0500378",
                        "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "remain": -1}]}]},
                    }
                },
                debounce_seconds=0.0,
            )
            removed = [
                e
                for e in await AmsSyncService.list_pending_events(session)
                if e.event_type == "spool_removed" and e.matched_item_id == spool_id
            ]
            assert len(removed) == 1
            assert (removed[0].metadata_json or {}).get("suggested_location_id") == global_loc_id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 4) Edit spool in item detail form to set per-spool default_storage_location_id
            edit_page = await client.get(f"/items/{spool_id}?edit=1")
            assert edit_page.status_code == 200
            assert 'name="attr_default_storage_location_id"' in edit_page.text

            upd_resp = await client.post(
                f"/items/{spool_id}/update",
                data={
                    "name": "Bambu PLA Black",
                    "attr_default_storage_location_id": str(custom_loc_id),
                },
                follow_redirects=False,
            )
            assert upd_resp.status_code == 303

        async with factory() as session:
            spool_after = await session.get(Item, spool_id)
            assert spool_after is not None
            assert (spool_after.attributes or {}).get("default_storage_location_id") == custom_loc_id
    finally:
        await dispose_engine()
        get_settings.cache_clear()
