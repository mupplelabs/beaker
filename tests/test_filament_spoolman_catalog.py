from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item
from app.services.settings_service import (
    DEFAULT_OPENFILAMENTDB_BASE_URL,
    SettingsService,
)
from plugins.filament import catalog as filament_catalog
from plugins.filament.catalog import (
    OpenFilamentDbCatalogService,
    map_catalog_entry_to_attributes,
)


async def _setup_temp_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    spoolman_dir = tmp_path / "spoolman"
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(filament_catalog, "DEFAULT_SPOOLMAN_DATA_DIR", spoolman_dir)
    OpenFilamentDbCatalogService.invalidate_cache()
    get_settings.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()
    return create_app(), spoolman_dir


def _sample_materials() -> list[dict[str, Any]]:
    return [
        {"material": "PLA", "density": 1.24, "extruder_temp": 210, "bed_temp": 60},
        {"material": "PETG", "density": 1.27, "extruder_temp": 240, "bed_temp": 80},
    ]


def _sample_filaments() -> list[dict[str, Any]]:
    return [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "manufacturer": "Prusament",
            "name": "Galaxy Black",
            "material": "PLA",
            "density": 1.24,
            "weight": 1000,
            "diameter": 1.75,
            "spool_weight": 201,
            "color_hex": "1E1E24",
            "color_hexes": None,
            "multi_color_direction": None,
            "extruder_temp": 215,
            "bed_temp": 60,
            "finish": "glitter",
            "pattern": "sparkle",
            "translucent": False,
            "glow": False,
        },
        {
            "id": "22222222-2222-2222-2222-222222222222",
            "manufacturer": "Polymaker",
            "name": "PolyLite Dual Silk Sunset",
            "material": "PLA",
            "density": 1.24,
            "weight": 1000,
            "diameter": 1.75,
            "spool_weight": 140,
            "color_hex": None,
            "color_hexes": ["FF5500", "AA00FF"],
            "multi_color_direction": "coaxial",
            "extruder_temp": 205,
            "bed_temp": 55,
            "finish": "silk",
            "pattern": None,
            "translucent": False,
            "glow": False,
        },
        {
            "id": "33333333-3333-3333-3333-333333333333",
            "manufacturer": "eSUN",
            "name": "Luminous Glow Green",
            "material": "PETG",
            "density": None,
            "weight": 1000,
            "diameter": 1.75,
            "spool_weight": None,
            "color_hex": "33FF66",
            "color_hexes": None,
            "multi_color_direction": None,
            "extruder_temp": None,
            "bed_temp": None,
            "finish": None,
            "pattern": None,
            "translucent": True,
            "glow": True,
        },
    ]


@pytest.mark.asyncio
async def test_atomic_sync_and_local_cache_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, spoolman_dir = await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()
    materials = _sample_materials()
    filaments = _sample_filaments()
    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path.endswith("/filaments.json"):
            return httpx.Response(200, json=filaments)
        if request.url.path.endswith("/materials.json"):
            return httpx.Response(200, json=materials)
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    try:
        async with factory() as session:
            cfg = await SettingsService.get_effective_filament_config(session)
            assert cfg.openfilamentdb_base_url == DEFAULT_OPENFILAMENTDB_BASE_URL
            assert cfg.openfilamentdb_base_url == "https://api.openfilamentdatabase.org/spoolman"

            svc = OpenFilamentDbCatalogService(
                base_url=cfg.openfilamentdb_base_url,
                data_dir=spoolman_dir,
                http_client=mock_client,
            )
            res = await svc.sync_all(session, user_id=None)
            assert res.ok is True
            assert res.filament_count == 3
            assert res.material_count == 2
            assert requested_urls == [
                "https://api.openfilamentdatabase.org/spoolman/filaments.json",
                "https://api.openfilamentdatabase.org/spoolman/materials.json",
            ]
            assert (spoolman_dir / "filaments.json").is_file()
            assert (spoolman_dir / "materials.json").is_file()
            assert json.loads((spoolman_dir / "filaments.json").read_text("utf-8")) == filaments

            updated_cfg = await SettingsService.get_effective_filament_config(session)
            assert updated_cfg.openfilamentdb_entry_count == 3
            assert updated_cfg.openfilamentdb_material_count == 2
            assert updated_cfg.openfilamentdb_last_synced_at != ""
    finally:
        await mock_client.aclose()
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_filter_by_manufacturer_material_and_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, spoolman_dir = await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()
    spoolman_dir.mkdir(parents=True, exist_ok=True)
    (spoolman_dir / "filaments.json").write_text(json.dumps(_sample_filaments()), encoding="utf-8")
    (spoolman_dir / "materials.json").write_text(json.dumps(_sample_materials()), encoding="utf-8")

    try:
        async with factory() as session:
            await SettingsService.save_filament_settings(
                session,
                openfilamentdb_enabled=True,
                openfilamentdb_base_url=DEFAULT_OPENFILAMENTDB_BASE_URL,
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            mfr_resp = await client.get("/api/plugins/filament/catalog/manufacturers?q=poly")
            assert mfr_resp.status_code == 200
            mfr_data = mfr_resp.json()
            assert mfr_data["enabled"] is True
            assert [m["name"] for m in mfr_data["manufacturers"]] == ["Polymaker"]

            res1 = await client.get(
                "/api/plugins/filament/catalog/search?manufacturer=Prusament&material=PLA"
            )
            assert res1.status_code == 200
            items1 = res1.json()["items"]
            assert len(items1) == 1
            assert items1[0]["name"] == "Galaxy Black"

            res2 = await client.get("/api/plugins/filament/catalog/search?q=silk+sunset")
            assert res2.status_code == 200
            items2 = res2.json()["items"]
            assert len(items2) == 1
            assert items2[0]["color_hex"] is None
            assert items2[0]["color_hexes"] == ["FF5500", "AA00FF"]
            assert items2[0]["multi_color_direction"] == "coaxial"

            res3 = await client.get("/api/plugins/filament/catalog/search?material=PETG&q=glow")
            assert res3.status_code == 200
            items3 = res3.json()["items"]
            assert len(items3) == 1
            # Fallback from materials.json when extruder_temp / bed_temp / density are null
            assert items3[0]["extruder_temp"] == 240
            assert items3[0]["bed_temp"] == 80
            assert items3[0]["density"] == 1.27
            assert items3[0]["spool_weight"] is None
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_prefill_mapping_and_capture_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, spoolman_dir = await _setup_temp_app(tmp_path, monkeypatch)
    spoolman_dir.mkdir(parents=True, exist_ok=True)
    (spoolman_dir / "filaments.json").write_text(json.dumps(_sample_filaments()), encoding="utf-8")
    (spoolman_dir / "materials.json").write_text(json.dumps(_sample_materials()), encoding="utf-8")

    svc = OpenFilamentDbCatalogService(data_dir=spoolman_dir)
    all_items = svc.search()
    single, multi, null_spool = all_items[0], all_items[1], all_items[2]

    attrs_single = map_catalog_entry_to_attributes(single)
    assert attrs_single["brand"] == "Prusament"
    assert attrs_single["material"] == "PLA"
    assert attrs_single["color_name"] == "Galaxy Black"
    assert attrs_single["color_hex"] == "#1E1E24"
    assert attrs_single["diameter_mm"] == 1.75
    assert attrs_single["tare_weight_g"] == 201.0
    assert attrs_single["nominal_weight_g"] == 1000.0
    assert attrs_single["temp_nozzle"] == "215"
    assert attrs_single["temp_bed"] == "60"
    assert attrs_single["catalog_id"] == "ofd_11111111-1111-1111-1111-111111111111"
    assert attrs_single["finish"] == "glitter"
    assert attrs_single["pattern"] == "sparkle"
    assert attrs_single["translucent"] is False
    assert attrs_single["glow"] is False

    attrs_multi = map_catalog_entry_to_attributes(multi)
    assert attrs_multi["color_hex"] == "#FF5500"
    assert attrs_multi["finish"] == "silk"

    attrs_null = map_catalog_entry_to_attributes(null_spool)
    assert "tare_weight_g" not in attrs_null
    assert attrs_null["temp_nozzle"] == "240"
    assert attrs_null["temp_bed"] == "80"
    assert attrs_null["translucent"] is True
    assert attrs_null["glow"] is True

    factory = get_session_factory()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/items/capture/filament",
                data={
                    "brand": "eSUN",
                    "material": "PETG",
                    "color_name": "Luminous Glow Green",
                    "color_hex": "#33FF66",
                    "diameter_mm": "1.75",
                    "net_weight_g": "1000",
                    "nominal_weight_g": "1000",
                    "temp_nozzle": "240",
                    "temp_bed": "80",
                    "catalog_id": "33333333-3333-3333-3333-333333333333",
                    "finish": "",
                    "pattern": "",
                    "translucent": "true",
                    "glow": "true",
                },
            )
            assert resp.status_code == 303

        async with factory() as session:
            item = (await session.execute(select(Item).order_by(Item.id.desc()))).scalars().first()
            assert item is not None
            assert item.attributes["catalog_id"] == "ofd_33333333-3333-3333-3333-333333333333"
            assert item.attributes["nominal_weight_g"] == 1000.0
            assert item.attributes["translucent"] is True
            assert item.attributes["glow"] is True
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_graceful_fallback_when_missing_catalog_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _spoolman_dir = await _setup_temp_app(tmp_path, monkeypatch)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Disabled toggle: endpoints return 200 with enabled=False and empty lists
            r_mfr = await client.get("/api/plugins/filament/catalog/manufacturers")
            assert r_mfr.status_code == 200
            assert r_mfr.json() == {"enabled": False, "manufacturers": [], "count": 0}

            r_search = await client.get("/api/plugins/filament/catalog/search?q=PLA")
            assert r_search.status_code == 200
            assert r_search.json() == {"enabled": False, "items": [], "count": 0}

            # 2. Enabled toggle, but local files do not exist yet: still 200 empty lists
            factory = get_session_factory()
            async with factory() as session:
                await SettingsService.save_filament_settings(
                    session,
                    openfilamentdb_enabled=True,
                    openfilamentdb_base_url=DEFAULT_OPENFILAMENTDB_BASE_URL,
                )

            r_mfr2 = await client.get("/api/plugins/filament/catalog/manufacturers")
            assert r_mfr2.status_code == 200
            assert r_mfr2.json() == {"enabled": True, "manufacturers": [], "count": 0}

            r_search2 = await client.get("/api/plugins/filament/catalog/search?q=PLA")
            assert r_search2.status_code == 200
            assert r_search2.json() == {"enabled": True, "items": [], "count": 0}

            # 3. Capture & Review page renders without error
            r_capture = await client.get("/items/capture?domain=filament")
            assert r_capture.status_code == 200
            assert 'data-testid="filament-catalog-search-box"' in r_capture.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()
