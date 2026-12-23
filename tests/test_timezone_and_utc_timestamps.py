from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import BambuPrinter, SystemSetting, to_utc_iso
from app.services import AuthService, InventoryService, SettingsService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_tz_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    monkeypatch.setenv("TZ", "")
    monkeypatch.setenv("SECRET_KEY", "unit-test-super-secret")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await dispose_engine()
    get_settings.cache_clear()


def test_to_utc_iso_handles_naive_aware_and_strings() -> None:
    assert to_utc_iso(None) == ""
    naive = datetime(2026, 12, 23, 21, 13, 0)
    assert to_utc_iso(naive) == "2026-12-23T21:13:00Z"

    cet = timezone(timedelta(hours=1))
    aware_cet = datetime(2026, 12, 23, 22, 13, 0, tzinfo=cet)
    assert to_utc_iso(aware_cet) == "2026-12-23T21:13:00Z"

    assert to_utc_iso("2026-12-23T21:13:00") == "2026-12-23T21:13:00Z"
    assert to_utc_iso("2026-12-23T21:13:00Z") == "2026-12-23T21:13:00Z"


async def test_admin_general_timezone_save_and_load(client: AsyncClient) -> None:
    resp = await client.get("/admin?tab=general")
    assert resp.status_code == 200
    assert 'data-timezone="auto"' in resp.text
    assert 'window.BEAKER_TIMEZONE = "auto"' in resp.text
    assert 'name="system_timezone"' in resp.text

    save_resp = await client.post(
        "/admin/settings/kiosk",
        data={
            "label_default_format": "62x29mm",
            "kiosk_default_locale": "de",
            "system_timezone": "Europe/Berlin",
            "kiosk_auto_logout_seconds": "60",
        },
        headers={"HX-Request": "true"},
    )
    assert save_resp.status_code == 200
    assert 'data-beaker-timezone="Europe/Berlin"' in save_resp.text
    assert '<option value="Europe/Berlin" selected>' in save_resp.text

    session_factory = get_session_factory()
    async with session_factory() as session:
        row = await session.get(SystemSetting, "system.timezone")
        assert row is not None
        assert row.value_json == "Europe/Berlin"
        cfg = await SettingsService.get_effective_kiosk_config(session)
        assert cfg.system_timezone == "Europe/Berlin"

    reload_resp = await client.get("/admin?tab=general")
    assert reload_resp.status_code == 200
    assert 'data-timezone="Europe/Berlin"' in reload_resp.text
    assert 'window.BEAKER_TIMEZONE = "Europe/Berlin"' in reload_resp.text


async def test_admin_general_timezone_env_fallback(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Europe/Vienna")
    get_settings.cache_clear()

    session_factory = get_session_factory()
    async with session_factory() as session:
        cfg = await SettingsService.get_effective_kiosk_config(session)
        assert cfg.system_timezone == "Europe/Vienna"

    resp = await client.get("/admin?tab=general")
    assert resp.status_code == 200
    assert 'data-timezone="Europe/Vienna"' in resp.text


async def test_admin_hardware_last_sync_outputs_utc_iso_z(client: AsyncClient) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        printer = BambuPrinter(
            printer_id="bambu-tz-test",
            name="Test X1C",
            host="192.168.1.50",
            port=8883,
            serial_number="00M09A123456789",
            tls=True,
            enabled=True,
            last_status="ok",
            # Naive UTC datetime as SQLite returns it
            last_synced_at=datetime(2026, 12, 23, 21, 13, 0, tzinfo=timezone.utc),
        )
        session.add(printer)
        await session.commit()

    resp = await client.get("/admin?tab=hardware")
    assert resp.status_code == 200
    assert 'data-utc="2026-12-23T21:13:00Z"' in resp.text
    assert 'datetime="2026-12-23T21:13:00Z"' in resp.text
