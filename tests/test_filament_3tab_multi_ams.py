"""Tests for the 3-sub-tab Filament UI (Bibliothek | AMS | Queue) and Multi-Printer / Multi-AMS support."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AmsEventQueue, Item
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


async def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "beaker_filament_3tab.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("BAMBU_ENABLED", "false")
    monkeypatch.setenv("BAMBU_HOST", "")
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
async def test_filament_disabled_shows_only_library_and_honest_unknown_weight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(a) bambu_ams_enabled=False shows only Bibliothek tab, hides AMS/Queue/capture banner, and shows '?' for unweighed 3rd-party spools."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            shelf = await InventoryService.create_location(session, name="Shelf B2")
            # 3rd-party spool without RFID and without confirmed manual weight
            spool_unknown = await InventoryService.create_item(
                session,
                user_id=1,
                name="Generic PETG Gray",
                plugin_type="filament",
                unit="g",
                initial_quantity=1000.0,
                storage_location_id=shelf.id,
                attributes={
                    "material": "PETG",
                    "color_hex": "#888888",
                    "color_name": "Gray",
                    "brand": "Generic",
                    "net_weight_g": 1000.0,
                },
            )
            # Bambu spool with RFID (known weight)
            spool_rfid = await InventoryService.create_item(
                session,
                user_id=1,
                name="Bambu PLA Basic Red",
                plugin_type="filament",
                unit="g",
                initial_quantity=720.0,
                storage_location_id=shelf.id,
                attributes={
                    "material": "PLA",
                    "color_hex": "#E11D48",
                    "color_name": "Red",
                    "brand": "Bambu Lab",
                    "rfid_uid": "AA11BB22CC33",
                    "net_weight_g": 720.0,
                    "nominal_weight_g": 1000.0,
                    "ams_slot": 1,
                    "ams_id": 0,
                    "ams_printer_id": "00M09A3B0500378",
                },
            )
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv = await client.get("/inventory?domain=filament")
            assert inv.status_code == 200
            html = inv.text

            # Only Bibliothek tab is visible; AMS & Queue tabs are completely hidden
            assert 'data-testid="filament-subtab-library"' in html
            assert 'data-testid="filament-subtab-ams"' not in html
            assert 'data-testid="filament-subtab-queue"' not in html
            assert 'data-testid="capture-ams-panel"' not in html

            # Honest '?' for unweighed 3rd-party spool vs real weight + RFID badge for Bambu spool
            assert f'data-testid="filament-unknown-weight-{spool_unknown.id}"' in html
            assert f'data-testid="filament-rfid-badge-{spool_rfid.id}"' in html
            assert "720 / 1000 g" in html

            # Filament library table headers & shortened AMS location chip with serial tooltip
            assert '<th scope="col">Spool</th>' in html
            assert '<th scope="col" class="th-card-specs">Fill Level</th>' in html
            assert '<th scope="col">Component &amp; MPN</th>' not in html
            assert "Color Hex · Ø" not in html
            assert "AMS-A · A1" in html
            assert 'title="00M09A3B0500378 · AMS-A · A1"' in html

            # Capture page banner is also hidden
            cap = await client.get("/items/capture?domain=filament")
            assert cap.status_code == 200
            assert 'data-testid="capture-ams-pending-banner"' not in cap.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_multi_printer_multi_ams_rendering_and_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(b) 2 printers with 2 AMS units each render collapsible AMS-A/AMS-B cards, printer filter bar, Synced pill, and no static banner."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.50",
                    "bambu.serial": "X1C-001",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )

            p1_payload = {
                "print": {
                    "serial": "X1C-001",
                    "gcode_state": "FINISH",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {"id": "0", "tag_uid": "RFIDP1A1", "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 90, "tray_weight": "1000"},
                                    {"id": "1", "tag_uid": "RFIDP1A2", "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 50, "tray_weight": "1000"},
                                ],
                            },
                            {
                                "id": "1",
                                "tray": [
                                    {"id": "0", "tag_uid": "RFIDP1B1", "tray_type": "ASA", "tray_color": "0000FFFF", "remain": 40, "tray_weight": "1000"},
                                ],
                            },
                        ]
                    },
                }
            }
            p2_payload = {
                "print": {
                    "serial": "P1S-002",
                    "gcode_state": "IDLE",
                    "ams": {
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {"id": "0", "tag_uid": "RFIDP2A1", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 100, "tray_weight": "1000"},
                                ],
                            },
                            {
                                "id": "1",
                                "tray": [
                                    {"id": "2", "tag_uid": "RFIDP2B3", "tray_type": "TPU", "tray_color": "FFAA00FF", "remain": 60, "tray_weight": "1000"},
                                ],
                            },
                        ]
                    },
                }
            }
            await BambuService.process_event(session, p1_payload, debounce_seconds=0.0)
            await BambuService.process_event(session, p2_payload, debounce_seconds=0.0)
            await session.commit()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament")
            assert resp.status_code == 200
            html = resp.text

            # All 3 sub-tabs visible with consistent /inventory?domain=filament URLs
            assert 'data-testid="filament-subtab-library"' in html
            assert 'href="/inventory?domain=filament"' in html
            assert 'data-testid="filament-subtab-ams"' in html
            assert 'href="/inventory?domain=filament&tab=ams"' in html
            assert 'data-testid="filament-subtab-queue"' in html
            assert 'href="/inventory?domain=filament&tab=queue"' in html

            # Printer filter bar & "Nur mit offenen Spulen" checkbox
            assert 'data-testid="ams-filter-bar"' in html
            assert 'data-testid="ams-printer-filter-all"' in html
            assert 'data-testid="ams-printer-filter-X1C-001"' in html
            assert 'data-testid="ams-printer-filter-P1S-002"' in html
            assert 'data-testid="ams-filter-unknown-only"' in html

            # 4 collapsible AMS units (2 per printer) with Synced · HH:MM pill, mini dots, and warning badge
            for unit_key in ("X1C-001_ams_0", "X1C-001_ams_1", "P1S-002_ams_0", "P1S-002_ams_1"):
                assert f'data-testid="ams-unit-card-{unit_key}"' in html
                assert f'data-testid="ams-unit-header-{unit_key}"' in html
                assert f'data-testid="ams-synced-pill-{unit_key}"' in html
                assert f'data-testid="ams-mini-dots-{unit_key}"' in html
                assert f'data-testid="ams-unknown-badge-{unit_key}"' in html

            assert "AMS-A" in html
            assert "AMS-B" in html
            assert "FINISH" in html
            assert "IDLE" in html
            assert "Synced ·" in html
            # Static "Bambu AMS synced." banner is gone
            assert "Bambu AMS synced." not in html
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_queue_tab_eingelegt_entnommen_and_direct_import_no_drawer_bug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(c) Queue tab displays both 'eingelegt' and 'entnommen' spools, updates badge on direct import, and keeps details drawer closed."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            await SettingsService.update_many(
                session,
                {
                    "bambu.enabled": True,
                    "bambu.host": "192.168.1.55",
                    "bambu.serial": "X1C-001",
                    "bambu.unknown_spool_mode": "review_queue",
                },
                user_id=1,
            )
            # Active inserted spool
            await BambuService.process_event(
                session,
                {
                    "print": {
                        "serial": "X1C-001",
                        "gcode_state": "IDLE",
                        "ams": {
                            "ams": [
                                {
                                    "id": "0",
                                    "tray": [
                                        {
                                            "id": "0",
                                            "tag_uid": "INSERTED1111",
                                            "tray_type": "PLA",
                                            "tray_color": "00AE42FF",
                                            "remain": 80,
                                            "tray_weight": "1000",
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                },
                debounce_seconds=0.0,
            )
            # Unloaded (entnommen) spool in queue
            unloaded_evt = AmsEventQueue(
                printer_id="X1C-001",
                slot_index=3,
                last_printer_id="X1C-001",
                last_slot_index=3,
                rfid_uid="UNLOADED3333",
                material="PETG",
                material_label="Bambu PETG HF",
                color_hex="#1D4ED8",
                color_name="Blue",
                vendor="Bambu Lab",
                event_type="unknown_spool",
                status="pending",
                seen_count=3,
                metadata_json={"ams_id": 0, "nominal_weight_g": 1000, "remain_pct": 55},
            )
            session.add(unloaded_evt)
            await session.commit()
            await session.refresh(unloaded_evt)
            unloaded_id = unloaded_evt.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            inv = await client.get("/inventory?domain=filament")
            assert inv.status_code == 200
            html = inv.text

            assert 'data-testid="filament-queue-badge"' in html
            assert "eingelegt" in html
            assert "entnommen" in html
            assert "×3" in html

            # Direct import from Queue tab via HTMX
            imp = await client.post(
                f"/admin/integrations/bambu/queue/{unloaded_id}/create?source=inventory",
                data={"initial_weight_g": "550"},
                headers={"HX-Request": "true", "HX-Target": "capture-ams-panel"},
            )
            assert imp.status_code == 200
            assert imp.headers.get("HX-Trigger") == "beakerItemUpdated"
            imp_html = imp.text

            # No static banner, drawer stays closed (activeDetailSlot: null, Boolean(activeDetailSlot))
            assert "Bambu AMS synced." not in imp_html
            assert "activeDetailSlot: null" in imp_html
            assert 'x-show="Boolean(activeDetailSlot)"' in imp_html
            # OOB badge updated from 2 -> 1
            assert 'id="filament-queue-badge"' in imp_html
            assert 'hx-swap-oob="outerHTML"' in imp_html
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_filament_library_stock_pills_only_for_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Normal filament spools show no In-Stock pill; only Low (amber) and Empty/Leer (red) appear."""
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            normal = await InventoryService.create_item(
                session,
                user_id=1,
                name="Normal PLA",
                plugin_type="filament",
                unit="g",
                min_quantity=100.0,
                attributes={"material": "PLA", "nominal_weight_g": 1000, "weight_confirmed": True},
                initial_quantity=990.0,
            )
            low = await InventoryService.create_item(
                session,
                user_id=1,
                name="Low PETG",
                plugin_type="filament",
                unit="g",
                min_quantity=100.0,
                attributes={"material": "PETG", "nominal_weight_g": 1000, "weight_confirmed": True},
                initial_quantity=80.0,
            )
            empty = await InventoryService.create_item(
                session,
                user_id=1,
                name="Empty ASA",
                plugin_type="filament",
                unit="g",
                min_quantity=100.0,
                attributes={"material": "ASA", "nominal_weight_g": 1000, "weight_confirmed": True},
                initial_quantity=0.0,
            )
            await session.commit()
            normal_id, low_id, empty_id = normal.id, low.id, empty.id

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/inventory?domain=filament")
            assert resp.status_code == 200
            html = resp.text

            def _row_slice(item_id: int) -> str:
                marker = f'id="inv-item-row-{item_id}"'
                start = html.index(marker)
                end = html.index("</tr>", start)
                return html[start:end]

            normal_row = _row_slice(normal_id)
            assert "990 / 1000 g" in normal_row
            assert "99%" in normal_row
            assert "badge-in-stock-normal" not in normal_row
            assert "badge-ok" not in normal_row
            assert "badge-warn" not in normal_row
            assert "badge-danger" not in normal_row

            low_row = _row_slice(low_id)
            assert "badge-warn" in low_row
            assert "badge-danger" not in low_row
            assert "badge-ok" not in low_row

            empty_row = _row_slice(empty_id)
            assert "badge-danger" in empty_row
            assert "badge-warn" not in empty_row
            assert "badge-ok" not in empty_row
    finally:
        await dispose_engine()
        get_settings.cache_clear()
