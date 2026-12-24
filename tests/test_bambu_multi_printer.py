"""Tests for Multi-Printer Bambu Lab AMS support, migration, CRUD, and sequential polling (#28, #17)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AmsEventQueue, BambuPrinter, LocationHierarchyType, LocationType, StorageLocation
from app.services import AuthService, SettingsService
from app.services.integrations import BambuService
from app.services.integrations._mqtt import MqttTransportError
from app.services.integrations.ams_sync_service import AmsSyncService


@pytest.fixture(autouse=True)
def _reset_ams_state():
    BambuService.set_test_overrides(mqtt_poller=None)
    AmsSyncService.reset_debounce_cache()
    yield
    BambuService.set_test_overrides(mqtt_poller=None)
    AmsSyncService.reset_debounce_cache()


async def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "beaker_multi_printer.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("BAMBU_ENABLED", "false")
    monkeypatch.setenv("BAMBU_HOST", "")
    monkeypatch.setenv("BAMBU_SERIAL", "")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "")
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
async def test_legacy_single_printer_migration_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(a) Existing single-printer SystemSetting config is migrated idempotently into BambuPrinter."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)

    async with factory() as session:
        await SettingsService.set_setting(session, key="bambu.enabled", value=True, user_id=1)
        await SettingsService.set_setting(session, key="bambu.host", value="192.168.1.90", user_id=1)
        await SettingsService.set_setting(session, key="bambu.port", value=8883, user_id=1)
        await SettingsService.set_setting(session, key="bambu.serial", value="01P00ALEGACY01", user_id=1)
        await SettingsService.set_setting(session, key="bambu.printer_name", value="X1C-Legacy", user_id=1)
        await SettingsService.set_setting(session, key="bambu.access_code", value="secret-code-99", user_id=1)
        await SettingsService.set_setting(session, key="bambu.tls", value=True, user_id=1)

        # Existing AmsEventQueue & StorageLocation linked to legacy serial
        session.add(
            StorageLocation(
                name="Bambu AMS (01P00ALEGACY01)",
                code="bambu-ams-01p00alegacy01",
                location_type=LocationType.STANDARD,
                hierarchy_type=LocationHierarchyType.CABINET,
            )
        )
        session.add(
            AmsEventQueue(
                printer_id="01P00ALEGACY01",
                slot_index=1,
                rfid_uid="LEGACYRFID01",
                material="PLA",
                status="pending",
            )
        )
        await session.commit()

    async with factory() as session:
        migrated_first = await SettingsService.migrate_legacy_bambu_printer(session)
        assert migrated_first is True
        # Second call must be a no-op (idempotent)
        migrated_second = await SettingsService.migrate_legacy_bambu_printer(session)
        assert migrated_second is False

        printers = await SettingsService.list_bambu_printers(session)
        assert len(printers) == 1
        p = printers[0]
        assert p.printer_id == "01P00ALEGACY01"
        assert p.serial_number == "01P00ALEGACY01"
        assert p.name == "X1C-Legacy"
        assert p.host == "192.168.1.90"
        assert p.port == 8883
        assert p.tls is True
        assert p.access_code == "secret-code-99"
        assert p.enabled is True

        # Existing queue and storage location remain intact
        loc = (
            await session.execute(
                select(StorageLocation).where(StorageLocation.code == "bambu-ams-01p00alegacy01")
            )
        ).scalar_one_or_none()
        assert loc is not None
        evt = (
            await session.execute(
                select(AmsEventQueue).where(AmsEventQueue.printer_id == "01P00ALEGACY01")
            )
        ).scalar_one_or_none()
        assert evt is not None


@pytest.mark.asyncio
async def test_admin_multi_printer_crud_and_secret_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(b) Admin CRUD: add, edit without overwriting masked access_code, toggle, delete."""
    app, factory = await _setup_app(tmp_path, monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Create Printer 1
        create_resp = await client.post(
            "/admin/integrations/bambu/printers",
            data={
                "name": "X1C-Workbench",
                "host": "192.168.1.101",
                "port": "8883",
                "serial_number": "00M09A0001",
                "access_code": "top-secret-111",
                "tls_present": "1",
                "tls": "true",
                "enabled_present": "1",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert create_resp.status_code == 200
        assert "X1C-Workbench" in create_resp.text
        assert "top-secret-111" not in create_resp.text

        # 2. Edit Printer 1 with empty access_code -> must preserve existing secret
        edit_resp = await client.post(
            "/admin/integrations/bambu/printers/00M09A0001",
            data={
                "name": "X1C-Main",
                "host": "192.168.1.102",
                "port": "8883",
                "serial_number": "00M09A0001",
                "access_code": "",
                "tls_present": "1",
                "tls": "true",
                "enabled_present": "1",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert edit_resp.status_code == 200
        assert "X1C-Main" in edit_resp.text
        assert "top-secret-111" not in edit_resp.text

        async with factory() as session:
            p = await SettingsService.get_bambu_printer(session, "00M09A0001")
            assert p is not None
            assert p.name == "X1C-Main"
            assert p.host == "192.168.1.102"
            assert p.access_code == "top-secret-111"

            # Seed linked queue event & location to verify delete leaves them untouched
            session.add(
                StorageLocation(
                    name="Bambu AMS (00M09A0001)",
                    code="bambu-ams-00m09a0001",
                    location_type=LocationType.STANDARD,
                    hierarchy_type=LocationHierarchyType.CABINET,
                )
            )
            session.add(
                AmsEventQueue(
                    printer_id="00M09A0001",
                    slot_index=2,
                    rfid_uid="KEEPME001",
                    material="PETG",
                    status="pending",
                )
            )
            await session.commit()

        # 3. Toggle Printer 1 disabled
        toggle_resp = await client.post(
            "/admin/integrations/bambu/printers/00M09A0001/toggle",
            headers={"HX-Request": "true"},
        )
        assert toggle_resp.status_code == 200
        assert "Disabled" in toggle_resp.text

        # When all printers are disabled, inventory filament hides AMS/Queue tabs
        inv_disabled = await client.get("/inventory?domain=filament")
        assert inv_disabled.status_code == 200
        assert 'data-testid="filament-subtab-ams"' not in inv_disabled.text

        # Toggle back enabled -> AMS tab becomes visible
        await client.post(
            "/admin/integrations/bambu/printers/00M09A0001/toggle",
            headers={"HX-Request": "true"},
        )
        inv_enabled = await client.get("/inventory?domain=filament")
        assert inv_enabled.status_code == 200
        assert 'data-testid="filament-subtab-ams"' in inv_enabled.text

        # 4. Delete Printer 1 -> linked location & queue events stay intact
        del_resp = await client.post(
            "/admin/integrations/bambu/printers/00M09A0001/delete",
            headers={"HX-Request": "true"},
        )
        assert del_resp.status_code == 200

        async with factory() as session:
            assert await SettingsService.get_bambu_printer(session, "00M09A0001") is None
            loc = (
                await session.execute(
                    select(StorageLocation).where(StorageLocation.code == "bambu-ams-00m09a0001")
                )
            ).scalar_one_or_none()
            assert loc is not None
            evt = (
                await session.execute(
                    select(AmsEventQueue).where(AmsEventQueue.printer_id == "00M09A0001")
                )
            ).scalar_one_or_none()
            assert evt is not None


@pytest.mark.asyncio
async def test_sequential_polling_skips_disabled_and_isolates_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(c) Sequential polling: skips disabled printers, isolates errors on Printer A without blocking Printer B."""
    _app, factory = await _setup_app(tmp_path, monkeypatch)

    async with factory() as session:
        await SettingsService.create_bambu_printer(
            session,
            name="Printer-A-Offline",
            host="192.168.1.201",
            serial_number="SERIAL_A",
            access_code="codeA",
            enabled=True,
        )
        await SettingsService.create_bambu_printer(
            session,
            name="Printer-B-Disabled",
            host="192.168.1.202",
            serial_number="SERIAL_B_OFF",
            access_code="codeB",
            enabled=False,
        )
        await SettingsService.create_bambu_printer(
            session,
            name="Printer-C-Online",
            host="192.168.1.203",
            serial_number="SERIAL_C",
            access_code="codeC",
            enabled=True,
        )
        await session.commit()

    poll_order: list[str] = []
    active_calls = 0
    max_concurrent = 0

    async def _mock_poller(**kwargs):
        nonlocal active_calls, max_concurrent
        active_calls += 1
        max_concurrent = max(max_concurrent, active_calls)
        try:
            topic = kwargs["subscribe_topic"]
            poll_order.append(topic)
            await asyncio.sleep(0.01)
            if "SERIAL_A" in topic:
                raise MqttTransportError("Connection timed out after 5s")
            return json.dumps(
                {
                    "print": {
                        "gcode_state": "IDLE",
                        "ams": {
                            "ams": [
                                {
                                    "id": "0",
                                    "tray": [
                                        {
                                            "id": "0",
                                            "tag_uid": "UID_C_01",
                                            "tray_type": "PLA",
                                            "tray_color": "00AE42FF",
                                            "remain": 90,
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
            )
        finally:
            active_calls -= 1

    BambuService.set_test_overrides(mqtt_poller=_mock_poller)

    async with factory() as session:
        results = await AmsSyncService.poll_all_printers(session)

        # Sequential execution: never >1 concurrent poll, disabled printer skipped
        assert max_concurrent == 1
        assert poll_order == ["device/SERIAL_A/report", "device/SERIAL_C/report"]
        assert len(results) == 2
        assert results[0]["printer_id"] == "SERIAL_A"
        assert results[0]["ok"] is False
        assert results[1]["printer_id"] == "SERIAL_C"
        assert results[1]["ok"] is True

        p_a = await SettingsService.get_bambu_printer(session, "SERIAL_A")
        p_b = await SettingsService.get_bambu_printer(session, "SERIAL_B_OFF")
        p_c = await SettingsService.get_bambu_printer(session, "SERIAL_C")
        assert p_a is not None and p_a.last_status == "error"
        assert p_a.last_error and "timed out" in p_a.last_error.lower()
        assert p_b is not None and p_b.last_status == "disabled"
        assert p_b.last_synced_at is None
        assert p_c is not None and p_c.last_status == "ok"
        assert p_c.last_synced_at is not None
        assert p_c.last_error is None


@pytest.mark.asyncio
async def test_central_poll_interval_validation_and_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(d) Central poll_interval_seconds validates minimum 15s and persists via /admin."""
    app, factory = await _setup_app(tmp_path, monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Invalid (< 15s) returns 422
        bad_resp = await client.post(
            "/admin/settings/bambu/polling",
            data={"poll_interval_seconds": "5", "unknown_spool_mode": "review_queue"},
            headers={"HX-Request": "true"},
        )
        assert bad_resp.status_code == 422

        # Valid (>= 15s) saves and renders in /admin
        ok_resp = await client.post(
            "/admin/settings/bambu/polling",
            data={"poll_interval_seconds": "180", "unknown_spool_mode": "auto_create"},
            headers={"HX-Request": "true"},
        )
        assert ok_resp.status_code == 200
        assert 'value="180"' in ok_resp.text

    async with factory() as session:
        interval = await SettingsService.get_bambu_poll_interval_seconds(session)
        assert interval == 180
        cfg = await SettingsService.get_effective_bambu_config(session)
        assert cfg.poll_interval_seconds == 180
        assert cfg.unknown_spool_mode == "auto_create"


@pytest.mark.asyncio
async def test_printer_nickname_rename_preserves_relations_and_updates_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Renaming printer nickname (A -> B -> empty) keeps IDs/codes/QR/spools/queue intact and updates UI + fallback."""
    from app.models.entities import Item, ItemStock
    from app.services.integrations.bambu_service import BambuService

    app, factory = await _setup_app(tmp_path, monkeypatch)
    serial = "01P00ANICK999"

    async with factory() as session:
        printer = await SettingsService.create_bambu_printer(
            session,
            nickname="X1C-Werkbank",
            host="192.168.1.150",
            serial_number=serial,
            access_code="secret999",
            enabled=True,
        )
        assert printer.printer_id == serial
        assert printer.nickname == "X1C-Werkbank"
        assert await SettingsService.get_printer_display_name(session, serial) == "X1C-Werkbank"

        # Create virtual AMS container + slot 1 and link a spool + queue event
        ams_parent, slots = await AmsSyncService.ensure_ams_unit_locations(
            session, serial, ams_id=0, slot_count=4
        )
        slot1_loc = slots[1]
        orig_parent_id = ams_parent.id
        orig_parent_code = ams_parent.code
        orig_slot_id = slot1_loc.id
        orig_slot_code = slot1_loc.code
        assert ams_parent.name == "Bambu AMS (X1C-Werkbank)"

        spool = Item(
            name="Bambu PLA Matte Charcoal",
            plugin_type="filament",
            quantity=1000.0,
            unit="g",
            attributes={
                "material": "PLA",
                "color_name": "Charcoal",
                "color_hex": "#222222",
                "ams_printer_id": serial,
                "ams_id": 0,
                "ams_slot": 1,
                "rfid_uid": "RFIDNICK0001",
            },
        )
        session.add(spool)
        await session.flush()
        stock = ItemStock(item_id=spool.id, storage_location_id=slot1_loc.id, quantity=1000.0)
        session.add(stock)

        # Save live snapshot with slot 1 (linked) and slot 2 (unknown -> pending queue event)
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
                                    "tag_uid": "RFIDNICK0001",
                                    "tray_type": "PLA",
                                    "tray_sub_brands": "PLA Matte",
                                    "tray_color": "222222FF",
                                    "remain": 85,
                                },
                                {
                                    "id": "1",
                                    "tray_type": "PETG",
                                    "tray_sub_brands": "PETG Basic",
                                    "tray_color": "00AE42FF",
                                    "remain": 60,
                                },
                            ],
                        }
                    ]
                },
            }
        }
        await BambuService.process_event(
            session, payload, printer_serial=serial, debounce_seconds=0.0, locale="en"
        )
        await session.commit()
        spool_id = spool.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Rename nickname A -> B via /admin route
        rename_resp = await client.post(
            f"/admin/integrations/bambu/printers/{serial}",
            data={
                "nickname": "X1C-Oben",
                "host": "192.168.1.150",
                "port": "8883",
                "serial_number": serial,
                "access_code": "",
                "tls_present": "1",
                "tls": "true",
                "enabled_present": "1",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert rename_resp.status_code == 200
        assert "X1C-Oben" in rename_resp.text
        assert f'title="S/N: {serial}"' in rename_resp.text

        # (a) & (b) Verify DB relations, IDs, codes, QR code, and queue event remain intact
        async with factory() as session:
            assert await SettingsService.get_printer_display_name(session, serial) == "X1C-Oben"
            parent_after = await session.get(StorageLocation, orig_parent_id)
            slot_after = await session.get(StorageLocation, orig_slot_id)
            assert parent_after is not None
            assert parent_after.id == orig_parent_id
            assert parent_after.code == orig_parent_code
            assert parent_after.name == "Bambu AMS (X1C-Oben)"
            assert slot_after is not None
            assert slot_after.id == orig_slot_id
            assert slot_after.code == orig_slot_code

            linked_stock = (
                await session.execute(
                    select(ItemStock).where(
                        ItemStock.item_id == spool_id,
                        ItemStock.storage_location_id == orig_slot_id,
                    )
                )
            ).scalar_one_or_none()
            assert linked_stock is not None

            evt = (
                await session.execute(
                    select(AmsEventQueue).where(AmsEventQueue.printer_id == serial)
                )
            ).scalar_one_or_none()
            assert evt is not None
            assert evt.status == "pending"

        # (c) Verify Bibliothek, AMS, and Queue show new nickname "X1C-Oben" with serial tooltip
        lib_resp = await client.get("/inventory?domain=filament")
        assert lib_resp.status_code == 200
        assert "X1C-Oben · AMS-A · A1" in lib_resp.text
        assert f'title="{serial} · AMS-A · A1"' in lib_resp.text

        ams_resp = await client.get("/inventory?domain=filament&tab=ams")
        assert ams_resp.status_code == 200
        assert "X1C-Oben" in ams_resp.text
        assert f'title="X1C-Oben · {serial}"' in ams_resp.text

        queue_resp = await client.get("/inventory?domain=filament&tab=queue")
        assert queue_resp.status_code == 200
        queue_table = queue_resp.text.split('data-testid="ams-event-queue-table"', 1)[1].split("</table>", 1)[0]
        assert "X1C-Oben · AMS-A · A2" in queue_table
        assert f'title="X1C-Oben · {serial}"' in queue_table

        # Clear nickname -> must fall back to serial_number across helper, Bibliothek, AMS, and Queue
        clear_resp = await client.post(
            f"/admin/integrations/bambu/printers/{serial}",
            data={
                "nickname": "",
                "host": "192.168.1.150",
                "port": "8883",
                "serial_number": serial,
                "access_code": "",
                "tls_present": "1",
                "tls": "true",
                "enabled_present": "1",
                "enabled": "true",
            },
            headers={"HX-Request": "true"},
        )
        assert clear_resp.status_code == 200

        async with factory() as session:
            assert await SettingsService.get_printer_display_name(session, serial) == serial
            parent_cleared = await session.get(StorageLocation, orig_parent_id)
            assert parent_cleared is not None
            assert parent_cleared.name == f"Bambu AMS ({serial})"

        lib_fallback = await client.get("/inventory?domain=filament")
        assert f"{serial} · AMS-A · A1" in lib_fallback.text

        ams_fallback = await client.get("/inventory?domain=filament&tab=ams")
        assert f'title="{serial}"' in ams_fallback.text

        queue_fallback = await client.get("/inventory?domain=filament&tab=queue")
        queue_table_fb = queue_fallback.text.split('data-testid="ams-event-queue-table"', 1)[1].split("</table>", 1)[0]
        assert f'title="{serial}"' in queue_table_fb
        assert "X1C-Oben" not in queue_table_fb
