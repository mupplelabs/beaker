from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from plugins.filament.hooks import FilamentLookupChain
from plugins.filament.ofd_sqlite import FilamentLookupService


async def _setup_temp_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()
    return create_app()


def _build_mock_ofd_sqlite(db_path: Path) -> None:
    """Create a minimal OFD SQLite database with singular table names."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE brand (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL
            );
            CREATE TABLE material (
                id INTEGER PRIMARY KEY,
                material TEXT NOT NULL
            );
            CREATE TABLE filament (
                id INTEGER PRIMARY KEY,
                brand_id INTEGER,
                material_id INTEGER,
                name TEXT,
                material TEXT,
                min_print_temperature REAL,
                max_print_temperature REAL,
                min_bed_temperature REAL,
                max_bed_temperature REAL,
                dry_temperature REAL,
                dry_time REAL,
                density REAL,
                data_sheet_url TEXT,
                discontinued INTEGER DEFAULT 0
            );
            CREATE TABLE variant (
                id INTEGER PRIMARY KEY,
                filament_id INTEGER NOT NULL,
                name TEXT,
                color_hex TEXT,
                discontinued INTEGER DEFAULT 0
            );
            CREATE TABLE size (
                id INTEGER PRIMARY KEY,
                variant_id INTEGER NOT NULL,
                gtin TEXT,
                filament_weight REAL,
                empty_spool_weight REAL,
                diameter REAL,
                discontinued INTEGER DEFAULT 0
            );
            """
        )
        conn.execute("INSERT INTO brand (id, name) VALUES (1, 'SUNLU')")
        conn.execute("INSERT INTO material (id, material) VALUES (1, 'ABS')")
        conn.execute(
            """
            INSERT INTO filament (
                id, brand_id, material_id, name, material,
                min_print_temperature, max_print_temperature,
                min_bed_temperature, max_bed_temperature,
                dry_temperature, dry_time, density, data_sheet_url, discontinued
            ) VALUES (
                10, 1, 1, 'ABS', 'ABS',
                240, 260,
                90, 110,
                70, 4, 1.04, 'https://example.org/sunlu-abs.pdf', 0
            )
            """
        )
        conn.execute(
            """
            INSERT INTO variant (id, filament_id, name, color_hex, discontinued)
            VALUES (100, 10, 'Olive Green', '556B2F', 0)
            """
        )
        conn.execute(
            """
            INSERT INTO size (id, variant_id, gtin, filament_weight, empty_spool_weight, diameter, discontinued)
            VALUES (1000, 100, '6933582316068', 1000.0, 145.0, 1.75, 0)
            """
        )
        # Discontinued variant + leading-zero UPC-A / GTIN-14 test row
        conn.execute(
            """
            INSERT INTO variant (id, filament_id, name, color_hex, discontinued)
            VALUES (101, 10, 'Legacy Red', '#AA1122', 1)
            """
        )
        conn.execute(
            """
            INSERT INTO size (id, variant_id, gtin, filament_weight, empty_spool_weight, diameter, discontinued)
            VALUES (1001, 101, '0012345678905', 500.0, 120.0, 2.85, 0)
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_ofd_sqlite_lookup_sunlu_abs_olive_green(tmp_path: Path) -> None:
    db_path = tmp_path / "ofd" / "filaments.db"
    _build_mock_ofd_sqlite(db_path)

    svc = FilamentLookupService(db_path=db_path)
    res = svc.lookup_gtin("6933582316068")
    assert res is not None
    assert res["valid"] is True
    assert res["source"] == "openfilamentdb"
    attrs = res["attributes"]
    assert attrs["ean"] == "6933582316068"
    assert attrs["brand"] == "SUNLU"
    assert attrs["filament_name"] == "ABS"
    assert attrs["material"] == "ABS"
    assert attrs["color_name"] == "Olive Green"
    assert attrs["color_hex"] == "#556B2F"
    assert attrs["weight_g"] == 1000.0
    assert attrs["net_weight_g"] == 1000.0
    assert attrs["tare_weight_g"] == 145.0
    assert attrs["diameter_mm"] == 1.75
    assert attrs["temp_nozzle"] == "240-260"
    assert attrs["temp_bed"] == "90-110"
    assert attrs["dry_temperature"] == 70
    assert attrs["dry_time"] == 4
    assert attrs["density"] == 1.04
    assert attrs["datasheet_url"] == "https://example.org/sunlu-abs.pdf"
    assert attrs["discontinued"] is False


def test_ofd_sqlite_tolerant_gtin_matching_and_discontinued(tmp_path: Path) -> None:
    db_path = tmp_path / "ofd" / "filaments.db"
    _build_mock_ofd_sqlite(db_path)

    svc = FilamentLookupService(db_path=db_path)
    # Querying EAN-13 row using GTIN-14 with leading zero
    gtin14_res = svc.lookup_gtin("06933582316068")
    assert gtin14_res is not None
    assert gtin14_res["attributes"]["brand"] == "SUNLU"
    assert gtin14_res["attributes"]["color_name"] == "Olive Green"

    # Querying UPC-A (12 digits) stored with leading zeros in filaments.db
    upca_res = svc.lookup_gtin("012345678905")
    assert upca_res is not None
    assert upca_res["attributes"]["color_name"] == "Legacy Red"
    assert upca_res["attributes"]["color_hex"] == "#AA1122"
    assert upca_res["attributes"]["diameter_mm"] == 2.85
    assert upca_res["attributes"]["discontinued"] is True


@pytest.mark.asyncio
async def test_lookup_chain_uses_ofd_sqlite_primary_and_falls_back_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_temp_app(tmp_path, monkeypatch)
    try:
        async with get_session_factory()() as session:
            # 1. Missing DB -> graceful fallback (no exception)
            missing_db = tmp_path / "missing" / "filaments.db"
            chain_missing = FilamentLookupChain(
                ofd_service=FilamentLookupService(db_path=missing_db)
            )
            fallback = await chain_missing.lookup_ean(
                session, "6933582316068", hint_text="SUNLU ABS 1.75mm 1kg"
            )
            assert fallback["valid"] is True
            assert fallback["source"] == "heuristic"
            assert fallback["attributes"]["material"] == "ABS"

            # 2. Present DB -> primary OFD SQLite hit without HTTP calls when enabled
            from app.services.settings_service import SettingsService

            await SettingsService.save_filament_settings(session, openfilamentdb_enabled=True)
            db_path = tmp_path / "ofd" / "filaments.db"
            _build_mock_ofd_sqlite(db_path)
            chain = FilamentLookupChain(ofd_service=FilamentLookupService(db_path=db_path))
            hit = await chain.lookup_ean(session, "6933582316068")
            assert hit["valid"] is True
            assert hit["source"] == "openfilamentdb"
            assert hit["attributes"]["brand"] == "SUNLU"
            assert hit["attributes"]["color_name"] == "Olive Green"

            # 3. Unknown EAN -> graceful fallback, no error
            miss = await chain.lookup_ean(session, "4006381333931")
            assert miss["valid"] is True
            assert miss["source"] == "none"
            assert miss["attributes"]["ean"] == "4006381333931"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ofd_sqlite_atomic_sync_and_validation(tmp_path: Path) -> None:
    source_db = tmp_path / "source.db"
    _build_mock_ofd_sqlite(source_db)
    valid_bytes = source_db.read_bytes()

    target_db = tmp_path / "ofd" / "filaments.db"

    def _handler(request: httpx.Request) -> httpx.Response:
        if "bad" in str(request.url):
            return httpx.Response(200, content=b"not a sqlite file")
        return httpx.Response(200, content=valid_bytes)

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        svc = FilamentLookupService(db_path=target_db, http_client=client)
        res = await svc.sync_database(url="https://api.openfilamentdatabase.org/sqlite/filaments.db")
        assert res.ok is True
        assert res.size_count == 2
        assert target_db.is_file()

        # Invalid download must fail safely and keep existing target_db intact
        bad_res = await svc.sync_database(url="https://api.openfilamentdatabase.org/sqlite/bad.db")
        assert bad_res.ok is False
        assert target_db.is_file()
        assert list(target_db.parent.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_api_ean_endpoint_with_missing_and_present_ofd_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_app = await _setup_temp_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            # Missing DB: must return 200 (never 500) with fallback
            r_miss = await client.get("/api/v1/filament/ean/6933582316068")
            assert r_miss.status_code == 200
            assert r_miss.json()["valid"] is True

            # Create local filaments.db under DATA_DIR/ofd/filaments.db and enable OFD
            _build_mock_ofd_sqlite(tmp_path / "ofd" / "filaments.db")
            await client.post(
                "/admin/settings/filament",
                data={
                    "openfilamentdb_enabled_present": "1",
                    "openfilamentdb_enabled": "true",
                },
            )
            r_hit = await client.get("/api/v1/filament/ean/6933582316068")
            assert r_hit.status_code == 200
            body = r_hit.json()
            assert body["source"] == "openfilamentdb"
            assert body["attributes"]["brand"] == "SUNLU"
            assert body["attributes"]["color_name"] == "Olive Green"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_ofd_sqlite_catalog_and_admin_plugins_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.settings_service import SettingsService

    test_app = await _setup_temp_app(tmp_path, monkeypatch)
    _build_mock_ofd_sqlite(tmp_path / "ofd" / "filaments.db")
    try:
        factory = get_session_factory()
        async with factory() as session:
            await SettingsService.save_filament_settings(
                session,
                openfilamentdb_enabled=True,
            )

        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            r_mfr = await client.get("/api/plugins/filament/catalog/manufacturers")
            assert r_mfr.status_code == 200
            mfr_data = r_mfr.json()
            assert mfr_data["enabled"] is True
            assert [m["name"] for m in mfr_data["manufacturers"]] == ["SUNLU"]

            r_search = await client.get("/api/plugins/filament/catalog/search?manufacturer=SUNLU&q=olive")
            assert r_search.status_code == 200
            items = r_search.json()["items"]
            assert len(items) == 1
            assert items[0]["manufacturer"] == "SUNLU"
            assert items[0]["name"] == "Olive Green"
            assert items[0]["material"] == "ABS"
            assert items[0]["color_hex"] == "556B2F"

            r_admin = await client.get("/admin?tab=plugins")
            assert r_admin.status_code == 200
            html = r_admin.text
            assert 'data-testid="ofd-sqlite-status-badge"' in html
            assert "GTINs" in html
            assert 'id="sync-ofd-sqlite-btn"' in html
            assert "filament-openfilamentdb-base-url" not in html
            assert "sync-openfilamentdb-btn" not in html
            assert "/admin/filament/openfilamentdb/sync" not in html
    finally:
        await dispose_engine()
        get_settings.cache_clear()
