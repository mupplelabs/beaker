"""Tests for SpoolmanDB-Community local repo import, Tier-2 merge, and admin UI."""

from __future__ import annotations

import io
import json
import sqlite3
import zipfile
from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import dispose_engine, init_db
from app.main import create_app
from plugins.filament.ofd_sqlite import FilamentLookupService
from plugins.filament.spoolman_community import SpoolmanCommunitySyncService


def _build_mock_repo_tree(root: Path) -> Path:
    """Create a mock SpoolmanDB-Community `filaments/<vendor>/*.json` tree."""
    sunlu_dir = root / "filaments" / "sunlu"
    bambu_dir = root / "filaments" / "bambu_lab"
    sunlu_dir.mkdir(parents=True, exist_ok=True)
    bambu_dir.mkdir(parents=True, exist_ok=True)

    (sunlu_dir / "pla_plus.json").write_text(
        json.dumps(
            {
                "manufacturer": "SUNLU",
                "filaments": [
                    {
                        "name": "PLA+ {color_name}",
                        "material": "pla",
                        "density": 1.24,
                        "diameters": [1.75],
                        "extruder_temp": {"min": 210, "max": 230},
                        "bed_temp": 60,
                        "weights": [
                            {
                                "weight": 1000,
                                "spool_weight": 185,
                                "spool_type": "plastic",
                            }
                        ],
                        "colors": [
                            {
                                "name": "Olive Green",
                                "hex": "556B2F",
                                "ean": "06974500123450",
                                "product_code": "SL-PLA-OLV-1K",
                                "public_id": "sunlu_pla_olive_1000",
                            },
                            {
                                "name": "Matte Black",
                                "hex": "#111111",
                                "ean": "6974500999888",
                                "product_code": "SL-PLA-BLK-1K",
                                "public_id": "sunlu_pla_black_1000",
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    (bambu_dir / "petg_hf.json").write_text(
        json.dumps(
            [
                {
                    "name": "PETG HF",
                    "material": "PETG",
                    "color_name": "Signal Yellow",
                    "color_hex": "FFD100",
                    "diameter_mm": 1.75,
                    "weight_g": 1000,
                    "tare_weight_g": 250,
                    "temp_nozzle": "230-260",
                    "temp_bed": "70",
                    "ean": "6975337030119",
                    "product_code": "BL-PETG-YLW",
                    "public_id": "bambu_petg_hf_yellow",
                }
            ]
        ),
        encoding="utf-8",
    )
    return root


def _build_mock_repo_zip(root: Path) -> bytes:
    """Package `root/filaments/...` into an in-memory GitHub-style zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(root.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(root).as_posix()
                zf.write(file_path, arcname=f"SpoolmanDB-Community-main/{rel}")
    return buf.getvalue()


def _build_mock_ofd_with_gaps(db_path: Path) -> None:
    """Create a minimal Tier-1 `filaments.db` where `tare_weight_g` and `temp_nozzle` are NULL."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE brand (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE material (id INTEGER PRIMARY KEY, material TEXT NOT NULL);
            CREATE TABLE filament (
                id INTEGER PRIMARY KEY,
                brand_id INTEGER NOT NULL,
                material_id INTEGER,
                material TEXT,
                name TEXT NOT NULL,
                density REAL,
                min_print_temperature REAL,
                max_print_temperature REAL,
                min_bed_temperature REAL,
                max_bed_temperature REAL,
                dry_temperature REAL,
                dry_time REAL,
                data_sheet_url TEXT,
                discontinued INTEGER DEFAULT 0
            );
            CREATE TABLE variant (
                id INTEGER PRIMARY KEY,
                filament_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                color_hex TEXT,
                discontinued INTEGER DEFAULT 0
            );
            CREATE TABLE size (
                id INTEGER PRIMARY KEY,
                variant_id INTEGER NOT NULL,
                filament_weight REAL,
                empty_spool_weight REAL,
                diameter REAL,
                gtin TEXT,
                discontinued INTEGER DEFAULT 0
            );
            """
        )
        conn.execute("INSERT INTO brand (id, name) VALUES (1, 'SUNLU')")
        conn.execute("INSERT INTO material (id, material) VALUES (1, 'PLA')")
        conn.execute(
            """
            INSERT INTO filament (
                id, brand_id, material_id, material, name, density,
                min_print_temperature, max_print_temperature,
                min_bed_temperature, max_bed_temperature, discontinued
            ) VALUES (1, 1, 1, 'PLA', 'OFD PLA+ Olive', 1.24, NULL, NULL, 55, 65, 0)
            """
        )
        conn.execute(
            "INSERT INTO variant (id, filament_id, name, color_hex, discontinued) "
            "VALUES (1, 1, 'Olive Green', '556B2F', 0)"
        )
        conn.execute(
            "INSERT INTO size (id, variant_id, filament_weight, empty_spool_weight, diameter, gtin, discontinued) "
            "VALUES (1, 1, 1000.0, NULL, 1.75, '06974500123450', 0)"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_spoolman_community_import_and_normalization(tmp_path: Path) -> None:
    """(a) Recursive `filaments/<vendor>/*.json` import, normalization, and atomic DB sync."""
    repo_root = _build_mock_repo_tree(tmp_path / "repo")
    zip_bytes = _build_mock_repo_zip(repo_root)
    target_db = tmp_path / "spoolman_community.db"

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/main.zip")
        return httpx.Response(200, content=zip_bytes)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        svc = SpoolmanCommunitySyncService(db_path=target_db, http_client=client)
        res = await svc.sync_database(
            url="https://github.com/icezaza2543/SpoolmanDB-Community/archive/refs/heads/main.zip"
        )

    assert res.ok is True
    assert res.spool_count == 3
    assert res.files_parsed == 2
    assert target_db.is_file()

    status = svc.get_status()
    assert status.exists is True
    assert status.spool_count == 3

    # Verify SQLite indexes exist
    conn = sqlite3.connect(str(target_db))
    try:
        idx_names = {
            row[1]
            for row in conn.execute("PRAGMA index_list('filaments')").fetchall()
        }
        assert "idx_sc_ean_norm" in idx_names
        assert "idx_sc_ean_expr" in idx_names
        assert "idx_sc_product_code" in idx_names
        assert "idx_sc_public_id" in idx_names
        assert "idx_sc_manufacturer" in idx_names
        assert "idx_sc_material" in idx_names
    finally:
        conn.close()


def test_spoolman_community_lookup_by_identifiers_and_search(tmp_path: Path) -> None:
    """(b) Lookup by `ean`, `product_code`, `public_id`, and free-text search."""
    repo_root = _build_mock_repo_tree(tmp_path / "repo")
    db_path = tmp_path / "spoolman_community.db"
    svc = SpoolmanCommunitySyncService(db_path=db_path)
    res = svc.sync_from_directory(repo_root)
    assert res.ok is True

    # EAN lookup with leading-zero normalization
    ean_hit = svc.lookup_ean("6974500123450")
    assert ean_hit is not None
    assert ean_hit["source"] == "spoolman_community"
    assert ean_hit["sources"] == ["spoolman_community"]
    assert ean_hit["attributes"]["brand"] == "SUNLU"
    assert ean_hit["attributes"]["material"] == "PLA"
    assert ean_hit["attributes"]["color_hex"] == "#556B2F"
    assert ean_hit["attributes"]["tare_weight_g"] == 185.0
    assert ean_hit["attributes"]["temp_nozzle"] == "210-230"

    # product_code lookup (case-insensitive)
    pc_hit = svc.lookup_product_code("bl-petg-ylw")
    assert pc_hit is not None
    assert pc_hit["attributes"]["brand"] == "bambu_lab"
    assert pc_hit["attributes"]["material"] == "PETG"
    assert pc_hit["attributes"]["color_name"] == "Signal Yellow"

    # public_id lookup
    pid_hit = svc.lookup_public_id("sunlu_pla_black_1000")
    assert pid_hit is not None
    assert pid_hit["attributes"]["color_name"] == "Matte Black"
    assert pid_hit["attributes"]["color_hex"] == "#111111"

    # Free-text search (manufacturer + material + color)
    hits = svc.search(manufacturer="SUNLU", material="PLA", q="olive")
    assert len(hits) == 1
    assert hits[0]["name"] == "Olive Green"
    assert hits[0]["spool_weight"] == 185.0


def test_tier1_tier2_field_level_merge_and_fallback(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """(c)+(d) Field-level merge preserves OFD values, fills gaps, and falls back gracefully."""
    repo_root = _build_mock_repo_tree(tmp_path / "repo")
    sc_db = tmp_path / "spoolman_community.db"
    sc_svc = SpoolmanCommunitySyncService(db_path=sc_db)
    assert sc_svc.sync_from_directory(repo_root).ok is True

    ofd_db = tmp_path / "ofd" / "filaments.db"
    _build_mock_ofd_with_gaps(ofd_db)

    svc = FilamentLookupService(
        db_path=ofd_db,
        community_service=sc_svc,
        community_enabled=True,
    )

    # Tier-1 hit with gaps: OFD temp_bed ("55-65") and filament_name preserved;
    # missing tare_weight_g (185.0) and temp_nozzle ("210-230") filled from SpoolmanDB-Community.
    with caplog.at_level("INFO", logger="plugins.filament.ofd_sqlite"):
        merged = svc.lookup_gtin("6974500123450")
    assert merged is not None
    assert merged["source"] == "openfilamentdb"
    assert merged["sources"] == ["ofd", "spoolman_community"]
    assert "sources=['ofd', 'spoolman_community']" in caplog.text
    assert "merged_fields=['tare_weight_g', 'temp_nozzle']" in caplog.text
    attrs = merged["attributes"]
    assert attrs["filament_name"] == "OFD PLA+ Olive"
    assert attrs["temp_bed"] == "55-65"  # NOT overwritten by SpoolmanDB's "60"
    assert attrs["tare_weight_g"] == 185.0  # Filled from Tier 2
    assert attrs["temp_nozzle"] == "210-230"  # Filled from Tier 2

    # No Tier-1 hit -> falls back to Tier-2 SpoolmanDB-Community hit
    tier2_only = svc.lookup_gtin("6975337030119")
    assert tier2_only is not None
    assert tier2_only["source"] == "spoolman_community"
    assert tier2_only["sources"] == ["spoolman_community"]
    assert tier2_only["attributes"]["tare_weight_g"] == 250.0

    # Catalog search merges Tier-1 + Tier-2
    catalog_hits = svc.search(q="Signal Yellow")
    assert len(catalog_hits) == 1
    assert catalog_hits[0]["source"] == "spoolman_community"

    # (d) Disabled toggle -> Tier-2 is skipped cleanly
    disabled_merged = svc.lookup_gtin("6974500123450", spoolman_community_enabled=False)
    assert disabled_merged is not None
    assert disabled_merged["sources"] == ["ofd"]
    assert "tare_weight_g" not in disabled_merged["attributes"]
    assert svc.lookup_gtin("6975337030119", spoolman_community_enabled=False) is None

    # (d) Missing spoolman_community.db -> graceful fallback without error
    missing_sc = SpoolmanCommunitySyncService(db_path=tmp_path / "missing_sc.db")
    svc_missing = FilamentLookupService(
        db_path=ofd_db,
        community_service=missing_sc,
        community_enabled=True,
    )
    hit_without_t2 = svc_missing.lookup_gtin("6974500123450")
    assert hit_without_t2 is not None
    assert hit_without_t2["sources"] == ["ofd"]
    assert svc_missing.lookup_gtin("6975337030119") is None


@pytest.mark.asyncio
async def test_admin_plugins_spoolman_community_ui_and_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admin `/admin?tab=plugins` renders toggle, status, and atomic sync button."""
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'beaker.db'}")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    repo_root = _build_mock_repo_tree(tmp_path / "repo")
    zip_bytes = _build_mock_repo_zip(repo_root)

    async def fake_sync(self: SpoolmanCommunitySyncService, *, url: str | None = None):
        self._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=zip_bytes)
            )
        )
        try:
            return await SpoolmanCommunitySyncService._orig_sync_database(self, url=url)
        finally:
            await self._http_client.aclose()
            self._http_client = None

    monkeypatch.setattr(
        SpoolmanCommunitySyncService,
        "_orig_sync_database",
        SpoolmanCommunitySyncService.sync_database,
        raising=False,
    )
    monkeypatch.setattr(SpoolmanCommunitySyncService, "sync_database", fake_sync)

    app = create_app()
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/admin?tab=plugins")
            assert resp.status_code == 200
            assert 'data-testid="filament-spoolman-community-toggle"' in resp.text
            assert 'data-testid="spoolman-community-status-badge"' in resp.text
            assert 'id="sync-spoolman-community-btn"' in resp.text
            assert "Update SpoolmanDB-Community" in resp.text

            # Enable toggle via settings form
            save_resp = await client.post(
                "/admin/settings/filament",
                data={
                    "openfilamentdb_enabled_present": "1",
                    "openfilamentdb_enabled": "true",
                    "spoolman_community_enabled_present": "1",
                    "spoolman_community_enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert save_resp.status_code == 200
            assert 'data-testid="filament-spoolman-community-toggle"' in save_resp.text

            # Trigger atomic sync via button endpoint
            sync_resp = await client.post(
                "/admin/filament/spoolman-community/sync",
                headers={"HX-Request": "true"},
            )
            assert sync_resp.status_code == 200
            assert "3 " in sync_resp.text
            assert (tmp_path / "spoolman_community.db").is_file()

            # Verify EAN lookup & catalog search API use Tier-2 when enabled
            ean_resp = await client.get("/api/v1/filament/ean/6975337030119")
            assert ean_resp.status_code == 200
            ean_data = ean_resp.json()
            assert ean_data["source"] == "spoolman_community"
            assert ean_data["sources"] == ["spoolman_community"]
            assert ean_data["attributes"]["tare_weight_g"] == 250.0

            cat_resp = await client.get("/api/plugins/filament/catalog/search?q=Signal")
            assert cat_resp.status_code == 200
            cat_data = cat_resp.json()
            assert cat_data["enabled"] is True
            assert cat_data["count"] == 1
            assert cat_data["items"][0]["source"] == "spoolman_community"

            # When both toggles are OFF, neither OFD nor SpoolmanDB-Community is used
            _build_mock_ofd_with_gaps(tmp_path / "ofd" / "filaments.db")
            await client.post(
                "/admin/settings/filament",
                data={
                    "openfilamentdb_enabled_present": "1",
                    "spoolman_community_enabled_present": "1",
                },
                headers={"HX-Request": "true"},
            )
            both_off_ean = await client.get("/api/v1/filament/ean/6974500123450")
            assert both_off_ean.status_code == 200
            assert both_off_ean.json()["source"] == "none"

            # When only Tier-2 is ON, Tier-1 is skipped and Tier-2 answers
            await client.post(
                "/admin/settings/filament",
                data={
                    "openfilamentdb_enabled_present": "1",
                    "spoolman_community_enabled_present": "1",
                    "spoolman_community_enabled": "true",
                },
                headers={"HX-Request": "true"},
            )
            t2_only_ean = await client.get("/api/v1/filament/ean/6974500123450")
            assert t2_only_ean.status_code == 200
            assert t2_only_ean.json()["source"] == "spoolman_community"
            assert t2_only_ean.json()["sources"] == ["spoolman_community"]
    finally:
        await dispose_engine()
        get_settings.cache_clear()
