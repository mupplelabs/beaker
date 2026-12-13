from __future__ import annotations

import csv
import io
import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, ItemStock, StorageLocation
from app.services import (
    AiJobService,
    AuthService,
    BackupService,
    CategoryResolverService,
    FootprintService,
    PluginLoaderService,
    SECRET_MASK,
    SettingsService,
    get_footprint_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from scripts.sync_footprints import sync_from_sources


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase2_14_15.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_footprint_service().reload()
    get_i18n_service().reload()


def test_multi_repo_footprint_sync_and_custom_dropin_folder(tmp_path: Path) -> None:
    # Build two local Part-DB-formatted repositories + a custom/ drop-in folder
    repo_a_lists = tmp_path / "repo_a_lists"
    repo_a_imgs = tmp_path / "repo_a_imgs" / "Package_DIP"
    repo_a_lists.mkdir(parents=True)
    repo_a_imgs.mkdir(parents=True)
    (repo_a_lists / "footprints.txt").write_text(
        "Package_DIP/DIP-8_W7.62mm\nPackage_SO/SOIC-8_3.9x4.9mm\n",
        encoding="utf-8",
    )
    (repo_a_imgs / "DIP-8_W7.62mm.svg").write_text("<svg>repo_a_dip8</svg>", encoding="utf-8")

    # Repo B (higher priority = 5) provides SOIC-8 image + extra module footprint
    repo_b_lists = tmp_path / "repo_b_lists"
    repo_b_imgs_so = tmp_path / "repo_b_imgs" / "Package_SO"
    repo_b_imgs_mod = tmp_path / "repo_b_imgs" / "RF_Module"
    repo_b_lists.mkdir(parents=True)
    repo_b_imgs_so.mkdir(parents=True)
    repo_b_imgs_mod.mkdir(parents=True)
    (repo_b_lists / "footprints.txt").write_text(
        "Package_SO/SOIC-8_3.9x4.9mm\nRF_Module/ESP32-WROOM-32\n",
        encoding="utf-8",
    )
    (repo_b_imgs_so / "SOIC-8_3.9x4.9mm.svg").write_text("<svg>repo_b_soic8</svg>", encoding="utf-8")
    (repo_b_imgs_mod / "ESP32-WROOM-32.svg").write_text("<svg>repo_b_esp32</svg>", encoding="utf-8")

    target_dir = tmp_path / "footprints_out"
    custom_dir = target_dir / "custom"
    (custom_dir / "WorkshopModules").mkdir(parents=True)
    (custom_dir / "MySensorBreakout.svg").write_text("<svg>custom_flat</svg>", encoding="utf-8")
    (custom_dir / "WorkshopModules" / "Buck_MP1584.svg").write_text(
        "<svg>custom_nested</svg>", encoding="utf-8"
    )

    sources_json = target_dir / "footprint_sources.json"
    sources_json.write_text(
        json.dumps(
            {
                "version": "1.0",
                "custom_dir": "custom",
                "sources": [
                    {
                        "name": "repo-a-base",
                        "enabled": True,
                        "priority": 10,
                        "lists_dir": str(repo_a_lists),
                        "images_dir": str(tmp_path / "repo_a_imgs"),
                    },
                    {
                        "name": "repo-b-extra",
                        "enabled": True,
                        "priority": 5,
                        "lists_dir": str(repo_b_lists),
                        "images_dir": str(tmp_path / "repo_b_imgs"),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    result = sync_from_sources(target_dir=target_dir, sources_file=sources_json)
    assert result["count"] == 5
    assert result["matched_images"] == 5
    assert result["custom_count"] == 2

    # Verify offline --custom-only refresh picks up a newly dropped custom SVG without touching upstream repos
    (custom_dir / "NewCustomPad.svg").write_text("<svg>pad</svg>", encoding="utf-8")
    offline_res = sync_from_sources(
        target_dir=target_dir,
        sources_file=sources_json,
        custom_only=True,
    )
    assert offline_res["count"] == 6
    assert offline_res["custom_count"] == 3

    # Verify FootprintService live discovery & path traversal safety
    fp_srv = FootprintService(footprints_dir=target_dir)
    assert fp_srv.total_count == 6
    assert fp_srv.custom_count == 3
    resolved_buck = fp_srv.resolve_one("Buck_MP1584")
    assert resolved_buck is not None
    assert resolved_buck["id"] == "WorkshopModules:Buck_MP1584"
    assert fp_srv.resolve_image_file(resolved_buck["image"]) is not None
    assert fp_srv.resolve_image_file("../../etc/passwd") is None


def test_dynamic_plugin_table_columns_from_manifest(tmp_path: Path) -> None:
    p_dir = tmp_path / "plugins" / "fasteners"
    p_dir.mkdir(parents=True)
    (p_dir / "manifest.yaml").write_text(
        "name: fasteners\n"
        "version: '0.1.0'\n"
        "display_name: Fasteners\n"
        "icon: wrench\n"
        "default_unit: pcs\n"
        "attributes:\n"
        "  - key: thread\n"
        "    type: string\n"
        "    show_in_table: true\n"
        "  - key: length\n"
        "    type: string\n"
        "    show_in_table: true\n"
        "  - key: drive_notes\n"
        "    type: string\n"
        "    show_in_table: false\n",
        encoding="utf-8",
    )
    loader = PluginLoaderService(plugins_dir=tmp_path / "plugins")
    cols = loader.get_table_columns("fasteners")
    assert [c["key"] for c in cols] == ["thread", "length"]


@pytest.mark.asyncio
async def test_dark_mode_footprint_badge_partdb_export_stats_and_pcb_inspector(
    client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        ic_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.ics.analog")
            )
        ).scalar_one()
        reg_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.ics.power")
            )
        ).scalar_one()
        cap_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.passives.capacitors")
            )
        ).scalar_one()
        board_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.boards")
            )
        ).scalar_one()

        shelf = StorageLocation(name="IC Tray A1", code="BKR:LOC:ICA1")
        session.add(shelf)
        await session.flush()

        # Dark-line DIP-8 IC without uploaded camera photo -> must render high-contrast footprint badge!
        ne555 = Item(
            plugin_type="electronics",
            code="ITM-NE555",
            name="NE555P Precision Timer",
            description="Dual/Single bipolar timer IC",
            category_id=ic_cat.id,
            unit="pcs",
            min_quantity=5,
            attributes={
                "mpn": "NE555P",
                "manufacturer": "Texas Instruments",
                "package": "DIP-8",
                "footprint": "Package_DIP:DIP-8_W7.62mm",
                "voltage": "4.5V–16V",
                "datasheet_url": "https://www.ti.com/lit/ds/symlink/ne555.pdf",
                "component_class": "ic",
            },
        )
        ams1117 = Item(
            plugin_type="electronics",
            code="ITM-AMS1117",
            name="AMS1117-3.3 LDO Regulator",
            category_id=reg_cat.id,
            unit="pcs",
            attributes={"mpn": "AMS1117-3.3", "package": "SOT-223", "voltage": "3.3V"},
        )
        c100n = Item(
            plugin_type="electronics",
            code="ITM-100N",
            name="100nF Decoupling MLCC",
            category_id=cap_cat.id,
            unit="pcs",
            attributes={"value": "100nF", "package": "0603", "component_class": "capacitor"},
        )
        esp_board = Item(
            plugin_type="electronics",
            code="ITM-ESP32DEV",
            name="ESP32-DevKitC V4",
            category_id=board_cat.id,
            unit="pcs",
            attributes={"mpn": "ESP32-DEVKITC-32D", "package": "Module"},
        )
        session.add_all([ne555, ams1117, c100n, esp_board])
        await session.flush()

        session.add_all(
            [
                ItemStock(item_id=ne555.id, storage_location_id=shelf.id, quantity=12),
                ItemStock(item_id=ams1117.id, storage_location_id=shelf.id, quantity=8),
                ItemStock(item_id=c100n.id, storage_location_id=shelf.id, quantity=200),
                ItemStock(item_id=esp_board.id, storage_location_id=shelf.id, quantity=3),
            ]
        )
        await SettingsService.update_many(
            session,
            {"llm.api_key": "super-secret-token", "kiosk.default_locale": "en"},
            user_id=1,
        )
        await session.commit()
        esp_board_id = esp_board.id

    # 1. Verify /inventory renders dynamic manifest columns & high-contrast item-thumb-footprint badge
    inv_resp = await client.get("/inventory?domain=electronics")
    assert inv_resp.status_code == 200
    inv_html = inv_resp.text
    assert 'data-plugin-columns="value,package,voltage"' in inv_html
    assert 'data-attr-key="package"' in inv_html
    assert "item-thumb-footprint" in inv_html
    assert "/api/footprints/image?path=" in inv_html

    # 2. Verify Part-DB compatible CSV & JSON exports + automatic CSV round-trip header recognition
    csv_resp = await client.get("/api/export/partdb.csv")
    assert csv_resp.status_code == 200
    parsed_csv = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(parsed_csv) == 4
    ne555_row = next(r for r in parsed_csv if r["Name"] == "NE555P Precision Timer")
    assert ne555_row["Footprint"] == "Package_DIP:DIP-8_W7.62mm"
    assert ne555_row["Manufacturer"] == "Texas Instruments"
    assert ne555_row["Manufacturer product number"] == "NE555P"
    assert ne555_row["Storage location"] == "IC Tray A1"
    assert float(ne555_row["Instock"]) == 12.0

    staged = BackupService.stage_csv_preview(csv_resp.content, filename="partdb_export.csv")
    assert staged.suggested_mapping["Instock"] == "quantity"
    assert staged.suggested_mapping["Mininstock"] == "min_quantity"
    assert staged.suggested_mapping["Manufacturer product number"] == "mpn"
    assert staged.suggested_mapping["Storage location"] == "location"

    json_resp = await client.get("/api/export/partdb.json")
    assert json_resp.status_code == 200
    partdb_payload = json_resp.json()
    assert partdb_payload["format"] == "part-db-compatible"
    assert partdb_payload["count"] == 4
    assert any(p["manufacturer_product_number"] == "NE555P" for p in partdb_payload["parts"])

    # 3. Verify WorkshopStatisticsResponse (/api/stats) & masked SystemSetting schema (/api/admin/settings/schema)
    stats_resp = await client.get("/api/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["total_items"] == 4
    assert stats["total_stock_units"] == pytest.approx(223.0)
    assert stats["plugins_loaded"] >= 1
    assert stats["tools_loaded"] >= 6

    settings_resp = await client.get("/api/admin/settings/schema")
    assert settings_resp.status_code == 200
    settings_items = {entry["key"]: entry for entry in settings_resp.json()}
    assert settings_items["llm.api_key"]["is_secret"] is True
    assert settings_items["llm.api_key"]["value"] == SECRET_MASK

    # 4. Verify standalone PCB Inspector tool decomposes ESP32-DevKitC & matches stocked AMS1117-3.3 + 100nF
    pcb_resp = await client.post(
        "/api/tools/electronics/pcb_inspector/execute",
        json={"board_query": "ESP32-DevKitC V4"},
    )
    assert pcb_resp.status_code == 200
    pcb_res = pcb_resp.json()["result"]
    assert pcb_res["subcomponents_count"] >= 6
    assert pcb_res["in_stock_count"] >= 2
    stocked_names = [c["part_name"] for c in pcb_res["subcomponents"] if c["in_stock"]]
    assert any("AMS1117-3.3" in n for n in stocked_names)
    assert any("100 nF" in n for n in stocked_names)

    # Also verify PCB Inspector auto-surfaces contextually on Development Board items
    board_drawer = await client.get(f"/items/{esp_board_id}/drawer")
    assert board_drawer.status_code == 200
    assert "pcb_inspector" in board_drawer.text
