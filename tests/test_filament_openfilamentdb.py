from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import FilamentCatalogCache
from app.services.settings_service import SettingsService
from plugins.filament.hooks import (
    FilamentLookupChain,
    LocalCacheProvider,
    OpenFilamentDbProvider,
)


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


def _sample_openfilamentdb_payload() -> dict[str, Any]:
    return {
        "version": "v2026.12.18",
        "generated_at": "2026-12-18T03:00:00Z",
        "brands": [
            {
                "id": "polymaker",
                "name": "Polymaker",
                "materials": [
                    {
                        "material": "PETG",
                        "filaments": [
                            {
                                "id": "polylite_petg",
                                "name": "PolyLite PETG",
                                "nozzle_temp_min": 230,
                                "nozzle_temp_max": 240,
                                "bed_temp_min": 70,
                                "bed_temp_max": 80,
                                "variants": [
                                    {
                                        "color_name": "Teal",
                                        "color_hex": "#008080",
                                        "sizes": [
                                            {
                                                "gtin": "6972233700016",
                                                "diameter_mm": 1.75,
                                                "spool_weight_g": 140,
                                                "filament_weight_g": 1000,
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }


@pytest.mark.asyncio
async def test_local_cache_hit_without_http_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()

    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    try:
        async with factory() as session:
            await SettingsService.save_filament_settings(
                session,
                openfilamentdb_enabled=True,
                openfilamentdb_base_url="https://api.openfilamentdatabase.org/api/v1",
            )
            session.add(
                FilamentCatalogCache(
                    ean="4006381333931",
                    source="openfilamentdb",
                    brand="eSUN",
                    material="PLA",
                    color_name="Fire Engine Red",
                    color_hex="#CC1122",
                    diameter_mm=1.75,
                    tare_weight_g=215.0,
                    temp_nozzle="205-225",
                    temp_bed="60",
                    dataset_version="v2026.12.18",
                )
            )
            await session.commit()

            chain = FilamentLookupChain(http_client=mock_client)
            res = await chain.lookup_ean(session, "4006381333931")
            assert res["valid"] is True
            assert res["source"] == "local_cache"
            assert res["dataset_version"] == "v2026.12.18"
            assert res["attributes"]["brand"] == "eSUN"
            assert res["attributes"]["material"] == "PLA"
            assert res["attributes"]["color_hex"] == "#CC1122"
            assert res["attributes"]["tare_weight_g"] == 215.0
            assert called is False
    finally:
        await mock_client.aclose()
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_openfilamentdb_sync_and_lookup_normalizes_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()
    payload = _sample_openfilamentdb_payload()
    requests_seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        return httpx.Response(200, json=payload)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    try:
        async with factory() as session:
            await SettingsService.save_filament_settings(
                session,
                openfilamentdb_enabled=True,
                openfilamentdb_base_url="https://api.openfilamentdatabase.org/api/v1",
            )
            chain = FilamentLookupChain(http_client=mock_client)
            res = await chain.lookup_ean(session, "6972233700016")

            assert len(requests_seen) == 1
            assert requests_seen[0] == "https://api.openfilamentdatabase.org/api/v1/index.json"
            assert res["valid"] is True
            assert res["source"] == "openfilamentdb"
            attrs = res["attributes"]
            assert attrs["ean"] == "6972233700016"
            assert attrs["brand"] == "Polymaker"
            assert attrs["material"] == "PETG"
            assert attrs["color_name"] == "Teal"
            assert attrs["color_hex"] == "#008080"
            assert attrs["diameter_mm"] == 1.75
            assert attrs["tare_weight_g"] == 140.0
            assert attrs["temp_nozzle"] == "230-240"
            assert attrs["temp_bed"] == "70-80"

            cached_row = (
                await session.execute(
                    select(FilamentCatalogCache).where(
                        FilamentCatalogCache.ean == "6972233700016"
                    )
                )
            ).scalar_one_or_none()
            assert cached_row is not None
            assert cached_row.dataset_version == "v2026.12.18"
            assert cached_row.dataset_generated_at == "2026-12-18T03:00:00Z"

            cfg = await SettingsService.get_effective_filament_config(session)
            assert cfg.openfilamentdb_last_version == "v2026.12.18"
            assert cfg.openfilamentdb_entry_count == 1
            assert cfg.openfilamentdb_last_synced_at != ""

            # Second lookup must hit SQLite cache with no extra HTTP request
            res2 = await chain.lookup_ean(session, "6972233700016")
            assert res2["source"] == "local_cache"
            assert len(requests_seen) == 1
    finally:
        await mock_client.aclose()
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_timeout_or_offline_falls_back_to_heuristic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=request)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler))

    try:
        async with factory() as session:
            await SettingsService.save_filament_settings(
                session,
                openfilamentdb_enabled=True,
                openfilamentdb_base_url="https://api.openfilamentdatabase.org/api/v1",
            )
            chain = FilamentLookupChain(http_client=mock_client, timeout_s=3.0)
            res = await chain.lookup_ean(
                session,
                "4006381333931",
                hint_text="Acme PETG Teal 1.75mm 1kg",
            )
            assert res["valid"] is True
            assert res["source"] == "heuristic"
            assert res["attributes"]["material"] == "PETG"
            assert res["attributes"]["net_weight_g"] == 1000.0

            res_manual = await chain.lookup_ean(session, "4006381333931")
            assert res_manual["valid"] is True
            assert res_manual["source"] == "none"
            assert res_manual["attributes"]["ean"] == "4006381333931"
    finally:
        await mock_client.aclose()
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_disabled_toggle_skips_http_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    await _setup_temp_app(tmp_path, monkeypatch)
    factory = get_session_factory()
    called = False

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json=_sample_openfilamentdb_payload())

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    try:
        async with factory() as session:
            cfg = await SettingsService.get_effective_filament_config(session)
            assert cfg.openfilamentdb_enabled is False

            chain = FilamentLookupChain(http_client=mock_client)
            res = await chain.lookup_ean(session, "6972233700016")
            assert called is False
            assert res["valid"] is True
            assert res["source"] == "none"
    finally:
        await mock_client.aclose()
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_admin_settings_sync_and_ean_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _setup_temp_app(tmp_path, monkeypatch)
    payload = _sample_openfilamentdb_payload()

    async def _fake_fetch(self: OpenFilamentDbProvider) -> Any:
        return payload

    monkeypatch.setattr(OpenFilamentDbProvider, "_fetch_bundle", _fake_fetch)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            save_resp = await client.post(
                "/admin/settings/filament",
                data={
                    "openfilamentdb_enabled_present": "1",
                    "openfilamentdb_enabled": "true",
                    "openfilamentdb_base_url": "https://mirror.example.org/api/v1/",
                },
                headers={"HX-Request": "true"},
            )
            assert save_resp.status_code == 200
            assert "https://mirror.example.org/api/v1" in save_resp.text

            sync_resp = await client.post(
                "/admin/filament/openfilamentdb/sync",
                headers={"HX-Request": "true"},
            )
            assert sync_resp.status_code == 200
            assert "v2026.12.18" in sync_resp.text

            ean_resp = await client.get("/api/v1/filament/ean/6972233700016")
            assert ean_resp.status_code == 200
            data = ean_resp.json()
            assert data["source"] == "local_cache"
            assert data["attributes"]["brand"] == "Polymaker"
            assert data["attributes"]["color_hex"] == "#008080"

            search_resp = await client.get("/api/v1/filament/catalog/search?q=Polymaker")
            assert search_resp.status_code == 200
            assert search_resp.json()["count"] == 1
    finally:
        await dispose_engine()
        get_settings.cache_clear()
