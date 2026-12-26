from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, ItemStock, StockTransaction, StorageLocation, SystemSetting
from app.services import (
    AuthService,
    CategoryResolverService,
    InventoryService,
    SettingsService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from app.services.lookup_service import HttpJsonLookupProvider, LookupRegistry
from app.services.plugin_service import PluginHttpJsonLookupConfig


def _build_zip(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return buf.getvalue()


SAMPLE_MANIFEST = """name: tea_stash
version: "1.2.0"
display_name: Tea Stash
description: Loose-leaf tea collection
icon: package
default_unit: g
categories_file: categories.yaml
settings:
  - key: api_token
    type: secret
    label: Tea API Token
    description: Optional API token for tea lookup
  - key: region
    type: enum
    options: [eu, us, jp]
    default: eu
    label: Region
  - key: auto_fetch
    type: boolean
    default: true
    label: Auto Fetch
  - key: timeout_s
    type: number
    default: 5
    label: Timeout (s)
  - key: endpoint_hint
    type: string
    default: default-hint
    label: Endpoint Hint
attributes:
  - key: origin
    type: string
    show_in_table: true
"""

SAMPLE_CATEGORIES = """plugin_type: tea_stash
categories:
  - slug: tea_stash
    name_en: Tea Stash
    name_de: Tee-Vorrat
  - slug: tea_stash.oolong
    parent_slug: tea_stash
    name_en: Oolong
    name_de: Oolong
"""


@pytest.fixture
async def plugin_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "beaker_test.db"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("ALLOW_UNSAFE_PLUGIN_UPLOAD", "false")
    get_settings.cache_clear()

    await configure_engine(f"sqlite+aiosqlite:///{db_file}")
    await init_db()

    loader = get_plugin_loader_service()
    loader.reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(
            session,
            repo_root=get_settings().repo_root,
            custom_plugins_dir=loader.custom_plugins_dir,
        )

    app = create_app()
    yield app, session_factory, data_dir

    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()


@pytest.mark.asyncio
async def test_zip_import_security_checks(plugin_env):
    app, _session_factory, _data_dir = plugin_env

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Missing manifest.yaml
        no_manifest = _build_zip({"readme.txt": "hello"})
        r1 = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("plugin.zip", no_manifest, "application/zip")},
        )
        assert r1.status_code == 400
        assert "manifest.yaml" in r1.json()["detail"]

        # 2. Path traversal
        traversal = _build_zip({"manifest.yaml": SAMPLE_MANIFEST, "../evil.txt": "bad"})
        r2 = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("evil.zip", traversal, "application/zip")},
        )
        assert r2.status_code == 400
        assert "traversal" in r2.json()["detail"].lower()

        # 3. Absolute path
        abs_zip = _build_zip({"manifest.yaml": SAMPLE_MANIFEST, "/etc/passwd": "nope"})
        r3 = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("abs.zip", abs_zip, "application/zip")},
        )
        assert r3.status_code == 400
        assert "absolute" in r3.json()["detail"].lower()

        # 4. Unsafe code files blocked by default (.py, .html, .js)
        for ext in ("lookup.py", "templates/view.html", "static/app.js"):
            unsafe_zip = _build_zip({"manifest.yaml": SAMPLE_MANIFEST, ext: "console.log(1)"})
            r_unsafe = await client.post(
                "/api/admin/plugins/import",
                files={"file": ("unsafe.zip", unsafe_zip, "application/zip")},
            )
            assert r_unsafe.status_code == 400
            assert "ALLOW_UNSAFE_PLUGIN_UPLOAD" in r_unsafe.json()["detail"]

        # 5. Built-in plugin collision blocked (409)
        builtin_zip = _build_zip({"manifest.yaml": "name: electronics\nversion: 1.0.0\n"})
        r5 = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("electronics.zip", builtin_zip, "application/zip")},
        )
        assert r5.status_code == 409

        # 6. Built-in plugin cannot be exported or deleted
        r_exp = await client.get("/api/admin/plugins/electronics/export")
        assert r_exp.status_code == 400
        r_del = await client.delete("/api/admin/plugins/electronics")
        assert r_del.status_code == 400


@pytest.mark.asyncio
async def test_zip_import_export_delete_and_orphan_purge(plugin_env):
    app, session_factory, data_dir = plugin_env

    wrapped_zip = _build_zip(
        {
            "tea_stash/manifest.yaml": SAMPLE_MANIFEST,
            "tea_stash/categories.yaml": SAMPLE_CATEGORIES,
            "tea_stash/locales/en.json": json.dumps({"plugins": {"tea_stash": {"display_name": "Tea Stash"}}}),
        }
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Import wrapper-folder ZIP
        res_imp = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("tea_stash.zip", wrapped_zip, "application/zip")},
        )
        assert res_imp.status_code == 200
        body = res_imp.json()
        assert body["ok"] is True
        assert body["plugin"]["name"] == "tea_stash"
        assert body["plugin"]["is_custom"] is True
        assert (data_dir / "custom_plugins" / "tea_stash" / "manifest.yaml").is_file()

        # Categories seeded
        async with session_factory() as session:
            cats = (
                await session.execute(
                    select(Category).where(Category.plugin_type == "tea_stash")
                )
            ).scalars().all()
            assert len(cats) == 2

            loc = StorageLocation(name="Tea Shelf", code="TEA-1")
            session.add(loc)
            await session.flush()
            item = Item(
                name="Ali Shan Oolong",
                plugin_type="tea_stash",
                category_id=cats[0].id,
                unit="g",
            )
            session.add(item)
            await session.flush()
            session.add(ItemStock(item_id=item.id, storage_location_id=loc.id, quantity=100))
            session.add(
                StockTransaction(
                    item_id=item.id,
                    storage_location_id=loc.id,
                    delta=100,
                    user_id=1,
                    reason="initial",
                )
            )
            await session.commit()

        # Export ZIP
        res_exp = await client.get("/api/admin/plugins/tea_stash/export")
        assert res_exp.status_code == 200
        assert res_exp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(res_exp.content), "r") as zf:
            names = set(zf.namelist())
            assert "tea_stash/manifest.yaml" in names
            assert "tea_stash/categories.yaml" in names

        # Delete WITHOUT purge -> plugin removed, DB data becomes orphaned
        res_del = await client.delete("/api/admin/plugins/tea_stash?purge_data=false")
        assert res_del.status_code == 200
        assert not (data_dir / "custom_plugins" / "tea_stash").exists()

        # Admin UI shows orphaned domain
        res_ui = await client.get("/admin?tab=plugins")
        assert res_ui.status_code == 200
        assert 'data-testid="orphaned-plugin-tea_stash"' in res_ui.text

        # Purge orphaned domain
        res_purge = await client.post("/api/admin/plugins/tea_stash/purge")
        assert res_purge.status_code == 200
        assert res_purge.json()["purged"] == {"items_deleted": 1, "categories_deleted": 2}

        async with session_factory() as session:
            rem_items = (
                await session.execute(select(Item).where(Item.plugin_type == "tea_stash"))
            ).scalars().all()
            rem_cats = (
                await session.execute(select(Category).where(Category.plugin_type == "tea_stash"))
            ).scalars().all()
            assert rem_items == []
            assert rem_cats == []


@pytest.mark.asyncio
async def test_delete_with_purge_data_true(plugin_env):
    app, session_factory, _data_dir = plugin_env
    zip_bytes = _build_zip({"manifest.yaml": SAMPLE_MANIFEST, "categories.yaml": SAMPLE_CATEGORIES})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_imp = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("tea.zip", zip_bytes, "application/zip")},
        )
        assert res_imp.status_code == 200

        async with session_factory() as session:
            item = Item(name="Sencha", plugin_type="tea_stash", unit="g")
            session.add(item)
            await session.commit()

        res_del = await client.delete("/api/admin/plugins/tea_stash?purge_data=true")
        assert res_del.status_code == 200
        assert res_del.json()["purged"]["items_deleted"] == 1
        assert res_del.json()["purged"]["categories_deleted"] == 2


@pytest.mark.asyncio
async def test_generic_plugin_settings_and_lookup_context(plugin_env):
    app, session_factory, _data_dir = plugin_env
    zip_bytes = _build_zip({"manifest.yaml": SAMPLE_MANIFEST})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_imp = await client.post(
            "/api/admin/plugins/import",
            files={"file": ("tea.zip", zip_bytes, "application/zip")},
        )
        assert res_imp.status_code == 200

        # Admin UI renders generic settings form and custom badge
        res_ui = await client.get("/admin?tab=plugins")
        assert res_ui.status_code == 200
        assert 'data-testid="plugin-origin-tea_stash"' in res_ui.text
        assert 'data-testid="plugin-settings-form-tea_stash"' in res_ui.text

        # Save settings via API
        res_put = await client.put(
            "/api/admin/plugins/tea_stash/settings",
            json={
                "values": {
                    "api_token": "super-secret-token-1234",
                    "region": "jp",
                    "auto_fetch": False,
                    "timeout_s": 12,
                    "endpoint_hint": "kyoto",
                }
            },
        )
        assert res_put.status_code == 200
        settings_ui = {s["key"]: s for s in res_put.json()["settings"]}
        assert settings_ui["api_token"]["value"] == ""
        assert settings_ui["api_token"]["has_value"] is True
        assert "super-secret" not in res_put.text
        assert settings_ui["region"]["value"] == "jp"
        assert settings_ui["auto_fetch"]["value"] is False
        assert settings_ui["timeout_s"]["value"] == 12

        # Empty secret preserves existing secret
        res_put2 = await client.put(
            "/api/admin/plugins/tea_stash/settings",
            json={"values": {"api_token": "", "region": "us"}},
        )
        assert res_put2.status_code == 200
        assert {s["key"]: s for s in res_put2.json()["settings"]}["api_token"]["has_value"] is True

        # Verify effective settings + LookupRegistry context injection + HttpJsonLookupProvider expansion
        captured: dict[str, object] = {}

        async def _fake_fetch(url: str, headers: dict[str, str], timeout_s: float):
            captured["url"] = url
            captured["headers"] = headers
            return {"title": "Gyokuro", "description": "Shaded green tea"}

        registry = LookupRegistry(register_builtins=False)
        registry.register(
            HttpJsonLookupProvider(
                name="tea_http",
                domain="tea_stash",
                config=PluginHttpJsonLookupConfig(
                    url="https://example.com/api/{settings.region}/search?q={query}",
                    headers={"Authorization": "Bearer {settings.api_token}"},
                ),
                fetch_json=_fake_fetch,
            )
        )
        async with session_factory() as session:
            eff = await SettingsService.get_effective_plugin_settings(session, "tea_stash")
            assert eff["api_token"] == "super-secret-token-1234"
            assert eff["region"] == "us"

            result = await registry.lookup(session, "tea_http", "gyokuro", domain="tea_stash")
            assert result.found is True
            assert captured["url"] == "https://example.com/api/us/search?q=gyokuro"
            assert captured["headers"] == {"Authorization": "Bearer super-secret-token-1234"}


@pytest.mark.asyncio
async def test_admin_htmx_plugin_lifecycle_and_settings(plugin_env):
    app, session_factory, data_dir = plugin_env
    zip_bytes = _build_zip({"manifest.yaml": SAMPLE_MANIFEST, "categories.yaml": SAMPLE_CATEGORIES})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # HTMX import
        res_imp = await client.post(
            "/admin/plugins/import",
            headers={"HX-Request": "true"},
            files={"file": ("tea.zip", zip_bytes, "application/zip")},
            data={"overwrite": "true"},
        )
        assert res_imp.status_code == 200
        assert 'data-testid="admin-plugin-imported"' in res_imp.text
        assert 'data-testid="plugin-origin-tea_stash"' in res_imp.text

        # HTMX save plugin settings
        res_set = await client.post(
            "/admin/plugins/tea_stash/settings",
            headers={"HX-Request": "true"},
            data={
                "setting__api_token": "htmx-secret-999",
                "setting__region": "jp",
                "present__auto_fetch": "1",
                "setting__timeout_s": "9",
                "setting__endpoint_hint": "uji",
            },
        )
        assert res_set.status_code == 200
        assert 'data-testid="admin-plugin-settings-saved"' in res_set.text

        async with session_factory() as session:
            eff = await SettingsService.get_effective_plugin_settings(session, "tea_stash")
            assert eff["api_token"] == "htmx-secret-999"
            assert eff["region"] == "jp"
            assert eff["auto_fetch"] is False
            assert eff["timeout_s"] == 9
            assert eff["endpoint_hint"] == "uji"

        # HTMX delete without purge, then purge orphaned
        res_del = await client.post(
            "/admin/plugins/tea_stash/delete",
            headers={"HX-Request": "true"},
            data={"purge_data": ""},
        )
        assert res_del.status_code == 200
        assert 'data-testid="admin-plugin-deleted"' in res_del.text
        assert 'data-testid="orphaned-plugin-tea_stash"' in res_del.text
        assert not (data_dir / "custom_plugins" / "tea_stash").exists()

        res_purge = await client.post(
            "/admin/plugins/tea_stash/purge",
            headers={"HX-Request": "true"},
        )
        assert res_purge.status_code == 200
        assert 'data-testid="admin-plugin-purged"' in res_purge.text
        assert 'data-testid="orphaned-plugin-tea_stash"' not in res_purge.text
