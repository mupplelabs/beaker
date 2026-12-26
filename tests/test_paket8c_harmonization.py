"""Tests for Paket 8C: filament & electronics Core-Harmonization."""

from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService, SettingsService
from app.services.plugin_service import get_plugin_loader_service


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    await AiJobService.clear_all_jobs()
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_paket8c.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    await dispose_engine()
    get_settings.cache_clear()


def test_filament_and_electronics_manifests_declare_core_capabilities() -> None:
    loader = get_plugin_loader_service()

    fil = loader.get_plugin("filament")
    assert fil is not None
    assert fil.views.enabled == ("list",)
    assert fil.tracking.mode == "capacity"
    assert fil.tracking.remaining_attr == "net_weight_g"
    assert fil.tracking.consume_steps == (10.0, 25.0, 50.0)
    assert fil.tracking.unit == "g"
    assert fil.capture.modes == ("barcode", "photo", "text", "manual")
    assert fil.capture.default == "barcode"
    assert fil.capture.barcode_target == "ean"
    assert fil.lookup.provider == "filament_ean"
    assert fil.lookup.auto_on_barcode is True
    assert loader.has_table_actions("filament") is True

    elec = loader.get_plugin("electronics")
    assert elec is not None
    assert elec.views.enabled == ("list",)
    assert elec.tracking.mode == "count"
    assert elec.capture.modes == ("photo", "text", "manual")
    assert elec.capture.default == "photo"
    assert elec.lookup.provider == "datasheet"


async def test_filament_generic_edit_and_electronics_generic_right_view(
    client: AsyncClient,
) -> None:
    loc = (await client.post("/api/locations", json={"name": "Shelf C1"})).json()

    # Filament edit form uses generic template (manifest-driven attr_color_hex + color picker)
    fil = (
        await client.post(
            "/api/items",
            json={
                "name": "Prusament PETG Jet Black",
                "plugin_type": "filament",
                "category_path": ["Filaments", "PETG"],
                "unit": "g",
                "initial_quantity": 1000,
                "storage_location_id": loc["id"],
                "attributes": {
                    "material": "PETG",
                    "brand": "Prusament",
                    "color_name": "Jet Black",
                    "color_hex": "#1A1A1A",
                    "net_weight_g": 1000,
                },
            },
        )
    ).json()

    fil_detail = await client.get(f"/items/{fil['id']}")
    assert fil_detail.status_code == 200
    assert "−50 g" in fil_detail.text
    assert "+50 g" in fil_detail.text

    fil_edit = await client.get(f"/items/{fil['id']}?edit=1")
    assert fil_edit.status_code == 200
    assert f'id="detail-edit-attr-color_hex-{fil["id"]}"' in fil_edit.text
    assert 'data-attr-type="string"' in fil_edit.text

    # Electronics right column uses right_generic.html (manifest-driven specs + url link)
    elec = (
        await client.post(
            "/api/items",
            json={
                "name": "NE555P Timer",
                "plugin_type": "electronics",
                "category_path": ["Electronics", "ICs", "Analog"],
                "unit": "pcs",
                "initial_quantity": 10,
                "storage_location_id": loc["id"],
                "attributes": {
                    "value": "555",
                    "package": "DIP-8",
                    "mpn": "NE555P",
                    "manufacturer": "Texas Instruments",
                    "datasheet_url": "https://www.ti.com/lit/ds/symlink/ne555.pdf",
                },
            },
        )
    ).json()

    elec_detail = await client.get(f"/items/{elec['id']}")
    assert elec_detail.status_code == 200
    assert "NE555P" in elec_detail.text
    assert "Texas Instruments" in elec_detail.text
    assert "https://www.ti.com/lit/ds/symlink/ne555.pdf" in elec_detail.text


async def test_kicad_httplib_gated_by_electronics_plugin_enabled(
    client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        await SettingsService.save_kicad_settings(session, enabled=True)
        await SettingsService.set_plugin_enabled(session, domain="electronics", enabled=False)

    resp_disabled = await client.get("/api/integrations/kicad/v1")
    assert resp_disabled.status_code == 403

    async with session_factory() as session:
        await SettingsService.set_plugin_enabled(session, domain="electronics", enabled=True)

    resp_enabled = await client.get("/api/integrations/kicad/v1")
    assert resp_enabled.status_code == 200


async def test_admin_plugins_tab_nests_kicad_and_filament_cards_under_plugins(
    client: AsyncClient,
) -> None:
    resp = await client.get("/admin?tab=plugins")
    assert resp.status_code == 200
    html = resp.text
    assert 'id="admin-plugin-manager-card"' in html
    assert 'id="admin-kicad-httplib-card"' in html
    assert 'id="admin-filament-settings-card"' in html
    # Both sit inside #admin-plugin-manager-card (before </section> of the plugin manager)
    mgr_section = html.split('id="admin-plugin-manager-card"', 1)[1].split("</section>", 1)[0]
    assert 'id="admin-kicad-httplib-card"' in mgr_section
    assert 'id="admin-filament-settings-card"' in mgr_section

    # Disabling filament hides its nested OpenFilamentDB / SpoolmanDB card
    session_factory = get_session_factory()
    async with session_factory() as session:
        await SettingsService.set_plugin_enabled(session, domain="filament", enabled=False)

    resp_fil_off = await client.get("/admin?tab=plugins")
    assert resp_fil_off.status_code == 200
    assert 'id="admin-filament-settings-card"' not in resp_fil_off.text
    assert 'id="admin-kicad-httplib-card"' in resp_fil_off.text

    # Disabling filament also hides Bambu Lab AMS card in Hardware tab
    hw_off = await client.get("/admin?tab=hardware")
    assert hw_off.status_code == 200
    assert 'data-testid="bambu-multi-printer-card"' not in hw_off.text

    async with session_factory() as session:
        await SettingsService.set_plugin_enabled(session, domain="filament", enabled=True)

    hw_on = await client.get("/admin?tab=hardware")
    assert hw_on.status_code == 200
    assert 'data-testid="bambu-multi-printer-card"' in hw_on.text
