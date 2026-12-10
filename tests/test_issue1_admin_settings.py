from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Role, User
from app.services import SECRET_MASK, AuthService, InventoryService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_admin_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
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


async def test_admin_all_tabs_visible_when_auth_disabled(client: AsyncClient) -> None:
    resp = await client.get("/admin")
    assert resp.status_code == 200
    html = resp.text
    assert 'id="admin-tab-kiosk"' in html
    assert 'id="admin-tab-themes"' in html
    assert 'id="admin-tab-llm"' in html
    assert 'id="admin-tab-categories"' in html
    assert 'id="admin-tab-backup"' in html
    assert 'id="admin-system-info-card"' in html
    assert "System Information" in html
    assert "AUTH_MODE" in html
    assert "Home-Lab Mode" in html
    assert "Offline-Ready · SQLite WAL" in html
    assert "Package Footprint Library" in html
    assert "Offline KiCad &amp; custom package symbols (local assets)." in html
    assert "Part-DB" not in html
    assert "PARTLENS_ENABLED" in html
    assert "Disabled (Zero-Dep)" in html
    assert "unit-test-super-secret" not in html
    assert SECRET_MASK in html

    # Legacy /admin/data redirects cleanly to /admin?tab=backup
    legacy = await client.get("/admin/data", follow_redirects=False)
    assert legacy.status_code == 303
    assert "/admin?tab=backup" in legacy.headers["location"]


async def test_system_setting_secret_masking_and_env_boundary(client: AsyncClient) -> None:
    # Immutable .env keys MUST be rejected with HTTP 400
    for forbidden_key in ("AUTH_MODE", "DATABASE_URL", "DATA_DIR", "SECRET_KEY", "ADMIN_INITIAL_PASSWORD"):
        bad = await client.post("/api/admin/settings", json={"settings": {forbidden_key: "hacked"}})
        assert bad.status_code == 400
        assert ".env" in bad.json()["detail"]

    # Save LLM provider + secret API key
    save_resp = await client.post(
        "/api/admin/settings/llm",
        json={
            "provider": "gemini",
            "base_url": "http://localhost:1234/v1",
            "model": "gemini-2.5-flash",
            "api_key": "AIzaSySecretTestKey123",
        },
    )
    assert save_resp.status_code == 200
    runtime = save_resp.json()["runtime"]
    assert runtime["llm.provider"] == "gemini"
    assert runtime["llm.model"] == "gemini-2.5-flash"
    assert runtime["llm.api_key"] == SECRET_MASK
    assert runtime["llm.has_api_key"] is True
    assert "AIzaSySecretTestKey123" not in save_resp.text

    # Re-submitting SECRET_MASK preserves the stored secret while updating model
    preserve_resp = await client.post(
        "/api/admin/settings/llm",
        json={
            "provider": "gemini",
            "base_url": "http://localhost:1234/v1",
            "model": "gemini-2.5-pro",
            "api_key": SECRET_MASK,
        },
    )
    assert preserve_resp.status_code == 200
    assert preserve_resp.json()["runtime"]["llm.model"] == "gemini-2.5-pro"

    # Live connection test uses preserved real secret when masked placeholder is sent
    captured_key: dict[str, str | None] = {"key": None}

    async def _fake_gemini(_sys: str, _usr: str, *, model: str | None = None, api_key: str | None = None):
        captured_key["key"] = api_key
        return {
            "suggested_name": "10kΩ 0805",
            "description": "Precision SMD resistor",
            "category_path": ["Electronics", "Resistors"],
            "is_new_category": False,
            "suggested_unit": "pcs",
            "attributes": {"value": "10kΩ", "package": "0805"},
            "confidence": 0.96,
        }

    with patch("app.services.llm_service.LLMService._call_gemini", side_effect=_fake_gemini):
        test_api = await client.post(
            "/api/admin/llm/test",
            json={"provider": "gemini", "model": "gemini-2.5-pro", "api_key": SECRET_MASK},
        )
        assert test_api.status_code == 200
        body = test_api.json()
        assert body["ok"] is True
        assert body["sample_name"] == "10kΩ 0805"
        assert captured_key["key"] == "AIzaSySecretTestKey123"

        # Also test HTMX partial endpoint
        htmx_resp = await client.post(
            "/admin/llm/test",
            data={"provider": "gemini", "model": "gemini-2.5-pro", "api_key": SECRET_MASK},
        )
        assert htmx_resp.status_code == 200
        assert "10kΩ 0805" in htmx_resp.text


async def test_kiosk_and_label_runtime_overrides_take_effect(client: AsyncClient) -> None:
    loc_resp = await client.post("/api/locations", json={"name": "Shelf Z"})
    loc_id = loc_resp.json()["id"]

    # Override default label format -> a4, default theme -> light, default locale -> de
    upd = await client.post(
        "/api/admin/settings/kiosk",
        json={
            "label_default_format": "a4",
            "kiosk_default_theme": "light",
            "kiosk_default_locale": "de",
            "kiosk_auto_logout_seconds": 120,
        },
    )
    assert upd.status_code == 200

    # Dashboard without cookie now defaults to German and Light theme!
    dash = await client.get("/")
    assert dash.status_code == 200
    assert 'lang="de"' in dash.text
    assert 'data-theme="light"' in dash.text
    assert "Werkstatt-Inventar" in dash.text

    # Label print view defaults to A4 format
    lbl = await client.get("/labels/print", params={"type": "location", "id": loc_id})
    assert lbl.status_code == 200
    assert "format-a4" in lbl.text


async def test_category_rename_and_merge(client: AsyncClient) -> None:
    # Create two items in duplicate AI-suggested categories
    item_a = await client.post(
        "/api/items",
        json={
            "name": "BME280 Breakout",
            "category_path": ["Electronics", "Env Sensors"],
            "initial_quantity": 3,
        },
    )
    item_b = await client.post(
        "/api/items",
        json={
            "name": "SHT31 Sensor",
            "category_path": ["Electronics", "Sensors"],
            "initial_quantity": 5,
        },
    )
    cat_dup_id = item_a.json()["category_id"]
    cat_target_id = item_b.json()["category_id"]
    assert cat_dup_id != cat_target_id

    # Rename target category leaf
    ren = await client.post(
        f"/api/admin/categories/{cat_target_id}/rename",
        json={"name": "Environmental Sensors"},
    )
    assert ren.status_code == 200
    assert ren.json()["name"] == "Environmental Sensors"

    # Merge duplicate category into renamed target category
    mrg = await client.post(
        "/api/admin/categories/merge",
        json={"source_category_id": cat_dup_id, "target_category_id": cat_target_id},
    )
    assert mrg.status_code == 200
    assert mrg.json()["moved_items"] == 1

    # Verify BME280 now sits under Environmental Sensors
    items = (await client.get("/api/items", params={"q": "BME280"})).json()
    assert len(items) == 1
    assert "Environmental Sensors" in items[0]["category_path"]

    # Create a new top-level Hardware branch and move Environmental Sensors under it (plus reject cycles)
    create_hw = await client.post(
        "/admin/categories/create",
        data={"category_path_str": "Hardware"},
        headers={"HX-Request": "true"},
    )
    assert create_hw.status_code == 200
    all_cats = (await client.get("/api/admin/categories")).json()
    hw_cat = next(c for c in all_cats if c["path"] == "Hardware")

    self_move = await client.post(
        "/api/admin/categories/move",
        json={"category_id": cat_target_id, "new_parent_id": cat_target_id},
    )
    assert self_move.status_code == 400

    move_resp = await client.post(
        "/admin/categories/move",
        data={"category_id": str(cat_target_id), "new_parent_id": str(hw_cat["id"])},
        headers={"HX-Request": "true"},
    )
    assert move_resp.status_code == 200
    assert "Hardware › Environmental Sensors" in move_resp.text


async def test_admin_rbac_tab_filtering_in_local_mode(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        maint_role = (
            await session.execute(select(Role).where(Role.name == "maintainer"))
        ).scalar_one()
        member_role = (
            await session.execute(select(Role).where(Role.name == "member"))
        ).scalar_one()
        session.add(
            User(
                username="lead_lena",
                display_name="Lena (Maintainer)",
                role_id=maint_role.id or 0,
                is_active=True,
            )
        )
        session.add(
            User(
                username="maker_max",
                display_name="Max (Member)",
                role_id=member_role.id or 0,
                is_active=True,
            )
        )
        await session.commit()

    monkeypatch.setenv("AUTH_MODE", "local")
    get_settings.cache_clear()

    # Unauthenticated guest -> 403 on /admin
    guest_resp = await client.get("/admin")
    assert guest_resp.status_code == 403

    # Regular member -> 403 on /admin
    client.cookies.set("beaker_user", "maker_max")
    member_resp = await client.get("/admin")
    assert member_resp.status_code == 403

    # Area maintainer -> 200 on /admin, sees ONLY Categories & Master Data tab, 403 on system:admin API
    client.cookies.set("beaker_user", "lead_lena")
    maint_resp = await client.get("/admin")
    assert maint_resp.status_code == 200
    assert 'id="admin-tab-categories"' in maint_resp.text
    assert 'id="admin-tab-llm"' not in maint_resp.text
    assert 'id="admin-tab-themes"' not in maint_resp.text
    assert 'id="admin-tab-kiosk"' not in maint_resp.text
    assert 'id="admin-tab-backup"' not in maint_resp.text

    maint_cats = await client.get("/api/admin/categories")
    assert maint_cats.status_code == 200

    maint_sys = await client.get("/api/admin/settings")
    assert maint_sys.status_code == 403

    maint_theme_save = await client.post("/api/admin/themes/save", json={"name": "Blocked", "base": "dark"})
    assert maint_theme_save.status_code == 403

    maint_asset_up = await client.post(
        "/api/admin/themes/assets",
        files={"file": ("blocked.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert maint_asset_up.status_code == 403

    maint_theme_del = await client.delete("/api/admin/themes/any-custom")
    assert maint_theme_del.status_code == 403
    maint_theme_del_form = await client.post("/admin/themes/delete", data={"theme_id": "any-custom"})
    assert maint_theme_del_form.status_code == 403
    client.cookies.clear()


async def test_part_db_ui_labels_removed_in_en_and_de(client: AsyncClient) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for locale_file in ("en.json", "de.json"):
        raw = (repo_root / "app" / "locales" / locale_file).read_text(encoding="utf-8")
        assert "part-db" not in raw.lower()

    # English UI checks: Dashboard, Settings (Catalogs & Locations), Capture / Component forms
    dash_en = (await client.get("/")).text
    assert "Local KiCad &amp; custom library" in dash_en
    assert "Part-DB" not in dash_en

    admin_en = (await client.get("/admin")).text
    assert "Package Footprint Library" in admin_en
    assert "Offline KiCad &amp; custom package symbols (local assets)." in admin_en
    assert "Part-DB" not in admin_en

    cap_en = (await client.get("/items/capture")).text
    assert "Package / Footprint" in cap_en
    assert "Part-DB" not in cap_en

    # German UI checks
    client.cookies.set("beaker_locale", "de")
    dash_de = (await client.get("/")).text
    assert "Lokale KiCad- &amp; Custom-Bibliothek" in dash_de
    assert "Part-DB" not in dash_de

    admin_de = (await client.get("/admin")).text
    assert "Bauform- &amp; Footprint-Bibliothek" in admin_de
    assert "Offline-Symbole für KiCad- &amp; eigene Bauformen (lokal gespeichert)." in admin_de
    assert "Part-DB" not in admin_de

    cap_de = (await client.get("/items/capture")).text
    assert "Bauform / Footprint" in cap_de
    assert "Part-DB" not in cap_de
    client.cookies.clear()
