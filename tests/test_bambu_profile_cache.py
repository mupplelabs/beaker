"""Tests for BambuStudio BBL filament profile cache and `resolve_tray_info`."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.database import get_session
from app.main import app
from app.services.settings_service import SettingsService
from plugins.filament.bambu_profiles import (
    BambuProfileCacheService,
    invalidate_profile_cache,
    resolve_tray_info,
)
from plugins.filament.schema import suggest_third_party_metadata


def _build_mock_bambu_tarball() -> bytes:
    """Create an in-memory `.tar.gz` mimicking BambuStudio's `resources/profiles/BBL/filament/`."""
    buf = io.BytesIO()
    files: dict[str, str] = {
        # Should be ignored (not under resources/profiles/BBL/filament/)
        "BambuStudio-master/resources/profiles/Generic/filament/ignored.json": json.dumps(
            {
                "filament_id": "IGNORED01",
                "filament_vendor": ["Generic"],
                "name": "Ignored Profile @BBL X1C",
                "filament_type": "PLA",
            }
        ),
        # Printer-specific duplicate for GFSNL07 (should lose to @base)
        "BambuStudio-master/resources/profiles/BBL/filament/SUNLU PLA+ @BBL X1C.json": json.dumps(
            {
                "filament_id": "GFSNL07",
                "filament_vendor": ["SUNLU"],
                "name": "SUNLU PLA+ Printer Variant @BBL X1C",
                "filament_type": "PLA",
            }
        ),
        # Base profile for GFSNL07 (should win deduplication)
        "BambuStudio-master/resources/profiles/BBL/filament/base/SUNLU PLA+ @base.json": json.dumps(
            {
                "filament_id": "GFSNL07",
                "filament_vendor": ["SUNLU"],
                "name": "SUNLU PLA+ @base",
                "filament_type": "PLA",
            }
        ),
        # Another profile without @base suffix (only @BBL A1)
        "BambuStudio-master/resources/profiles/BBL/filament/Bambu PLA Basic @BBL A1.json": json.dumps(
            {
                "filament_id": "GFA00",
                "filament_vendor": ["Bambu Lab"],
                "name": "Bambu PLA Basic @BBL A1",
                "filament_type": "PLA",
            }
        ),
        # Non-JSON file in the same folder should be ignored
        "BambuStudio-master/resources/profiles/BBL/filament/README.txt": "ignored",
    }

    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for arcname, content in files.items():
            raw = content.encode("utf-8")
            info = tarfile.TarInfo(name=arcname)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))

    return buf.getvalue()


@pytest.mark.asyncio
async def test_bambu_profile_cache_tarball_extract_dedup_and_atomic_write(tmp_path: Path) -> None:
    target = tmp_path / "bambu_tray_info_idx.json"
    tarball_bytes = _build_mock_bambu_tarball()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=tarball_bytes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = BambuProfileCacheService(
            cache_path=target,
            archive_url="https://example.test/BambuStudio.tar.gz",
            http_client=client,
        )
        res = await svc.sync_profiles()

    assert res.ok is True
    assert res.count == 2
    assert res.files_parsed == 3
    assert target.is_file()
    # No leftover temp files in directory
    assert [p.name for p in tmp_path.iterdir()] == ["bambu_tray_info_idx.json"]

    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["meta"]["count"] == 2
    assert payload["meta"]["last_synced_at"]
    assert "IGNORED01" not in payload["profiles"]
    # Base profile won over @BBL X1C duplicate, and @base suffix was stripped
    assert payload["profiles"]["GFSNL07"] == {
        "vendor": "SUNLU",
        "profile_name": "SUNLU PLA+",
        "material": "PLA",
    }
    # Printer suffix @BBL A1 was stripped
    assert payload["profiles"]["GFA00"] == {
        "vendor": "Bambu Lab",
        "profile_name": "Bambu PLA Basic",
        "material": "PLA",
    }


def test_resolve_tray_info_lookup_and_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "plugins.filament.bambu_profiles.default_bambu_profile_cache_path",
        lambda: tmp_path / "bambu_tray_info_idx.json",
    )
    invalidate_profile_cache()

    svc = BambuProfileCacheService()
    res = svc.sync_from_tarball_bytes(_build_mock_bambu_tarball())
    assert res.ok is True

    hit = resolve_tray_info("GFSNL07")
    assert hit == {
        "vendor": "SUNLU",
        "profile_name": "SUNLU PLA+",
        "material": "PLA",
    }
    assert resolve_tray_info("gfsnl07") == hit
    assert resolve_tray_info("UNKNOWN_CODE") is None
    assert resolve_tray_info("") is None
    assert resolve_tray_info(None) is None

    # suggest_third_party_metadata uses cached vendor for GFSNL07
    suggestion = suggest_third_party_metadata(tray_info_idx="GFSNL07", material="PLA")
    assert suggestion["suggested_brand"] == "SUNLU"
    assert suggestion["suggested_material_label"] == "SUNLU PLA+"

    # Update cache file directly and ensure mtime/size change invalidates cache
    cache_file = tmp_path / "bambu_tray_info_idx.json"
    updated = {
        "meta": {"count": 1, "last_synced_at": "2026-12-26T20:00:00+00:00"},
        "profiles": {
            "GFSNL07": {
                "vendor": "SUNLU",
                "profile_name": "SUNLU PLA+ 2.0",
                "material": "PLA",
            }
        },
    }
    cache_file.write_text(json.dumps(updated), encoding="utf-8")
    assert resolve_tray_info("GFSNL07")["profile_name"] == "SUNLU PLA+ 2.0"

    invalidate_profile_cache()


def test_resolve_tray_info_graceful_fallback_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "plugins.filament.bambu_profiles.default_bambu_profile_cache_path",
        lambda: tmp_path / "bambu_tray_info_idx.json",
    )
    invalidate_profile_cache()

    svc = BambuProfileCacheService()
    status = svc.get_status()
    assert status.exists is False
    assert status.count == 0
    assert resolve_tray_info("GFSNL07") is None

    # Corrupt JSON also falls back cleanly without raising
    (tmp_path / "bambu_tray_info_idx.json").write_text("{bad json", encoding="utf-8")
    assert resolve_tray_info("GFSNL07") is None

    invalidate_profile_cache()


@pytest.mark.asyncio
async def test_admin_hardware_bambu_profile_cache_ui_and_update_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "plugins.filament.bambu_profiles.default_bambu_profile_cache_path",
        lambda: tmp_path / "bambu_tray_info_idx.json",
    )
    invalidate_profile_cache()

    tarball_bytes = _build_mock_bambu_tarball()
    captured_urls: list[str] = []

    async def fake_sync_profiles(
        self: BambuProfileCacheService, *, url: str | None = None
    ):
        captured_urls.append(url or self.archive_url)
        return self.sync_from_tarball_bytes(tarball_bytes, source_url=url or self.archive_url)

    monkeypatch.setattr(BambuProfileCacheService, "sync_profiles", fake_sync_profiles)

    with TestClient(app) as client:
        # Initial state: not synced yet
        resp = client.get("/admin?tab=hardware")
        assert resp.status_code == 200
        assert "BBL Filament Profile Cache" in resp.text
        assert "Noch nicht synchronisiert" in resp.text

        # Snapshot existing SystemSetting values so the test does not pollute local DB
        async def _snapshot_settings() -> dict[str, object | None]:
            keys = (
                "bambu.profile_cache_url",
                "bambu.profile_cache_count",
                "bambu.profile_cache_last_synced_at",
            )
            async for session in get_session():
                rows = await SettingsService.get_all_db_rows(session)
                return {k: (rows[k].value_json if k in rows else None) for k in keys}
            return {}

        prev_settings = await _snapshot_settings()
        try:
            # Override URL via SystemSetting
            async def _set_url() -> None:
                async for session in get_session():
                    await SettingsService.update_many(
                        session,
                        {"bambu.profile_cache_url": "https://mirror.local/bambu.tar.gz"},
                        user_id=None,
                    )
                    break

            await _set_url()

            # Trigger Update button endpoint via HTMX
            upd = client.post(
                "/admin/integrations/bambu/profile-cache/update",
                headers={"HX-Request": "true"},
            )
            assert upd.status_code == 200
            assert captured_urls == ["https://mirror.local/bambu.tar.gz"]
            assert "BBL Filament Profile Cache updated." in upd.text
            assert "2 Profile" in upd.text
            assert "letzter Sync:" in upd.text
            assert (tmp_path / "bambu_tray_info_idx.json").is_file()

            # Metadata persisted in SystemSetting
            async def _check_settings() -> None:
                async for session in get_session():
                    rows = await SettingsService.get_all_db_rows(session)
                    assert rows["bambu.profile_cache_count"].value_json == 2
                    assert bool(rows["bambu.profile_cache_last_synced_at"].value_json)
                    break

            await _check_settings()
        finally:
            async def _restore_settings() -> None:
                from sqlalchemy import delete
                from app.models import SystemSetting

                async for session in get_session():
                    to_restore = {k: v for k, v in prev_settings.items() if v is not None}
                    to_delete = [k for k, v in prev_settings.items() if v is None]
                    if to_restore:
                        await SettingsService.update_many(session, to_restore, user_id=None)
                    if to_delete:
                        await session.execute(
                            delete(SystemSetting).where(SystemSetting.key.in_(to_delete))
                        )
                        await session.commit()
                    break

            await _restore_settings()

    invalidate_profile_cache()
