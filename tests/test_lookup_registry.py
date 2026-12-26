from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import (
    AuthService,
    CategoryResolverService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from app.services.datasheet_provider import DatasheetLookup
from app.services.lookup_service import (
    DatasheetLookupProvider,
    FilamentEanLookupProvider,
    IsbnLookupProvider,
    LookupProviderNotFoundError,
    LookupRegistry,
    LookupResult,
    get_lookup_registry,
)


def _create_vinyl_lookup_plugin(custom_plugins_dir: Path) -> Path:
    plugin_dir = custom_plugins_dir / "vinyl"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.yaml").write_text(
        """name: vinyl
version: "0.1.0"
display_name: Vinyl Records
icon: disc
default_unit: pcs
capture:
  modes: [barcode, manual]
  default: barcode
  barcode_target: catalog_no
lookup:
  provider: discogs_mock
  input_label: Catalog / Barcode
  placeholder: "Scan barcode or catalog no..."
  auto_on_barcode: true
attributes:
  - key: artist
    type: string
    show_in_table: true
  - key: catalog_no
    type: string
    show_in_table: true
""",
        encoding="utf-8",
    )
    (plugin_dir / "categories.yaml").write_text(
        """- slug: vinyl.jazz
  name: Jazz
""",
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps({"plugins": {"vinyl": {"display_name": "Vinyl Records"}}}),
        encoding="utf-8",
    )
    return plugin_dir


class _MockDiscogsProvider:
    name = "discogs_mock"
    domains = ("vinyl",)
    description = "Mock Discogs release lookup"

    async def lookup(
        self,
        session: AsyncSession,
        query: str,
        *,
        domain: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> LookupResult:
        if query == "NOTFOUND":
            return LookupResult(
                found=False,
                provider=self.name,
                query=query,
                error="Release not found",
            )
        return LookupResult(
            found=True,
            provider=self.name,
            query=query,
            name="Kind of Blue",
            description="1959 studio album by Miles Davis",
            category_slug="vinyl.jazz",
            category_path=["Jazz"],
            suggested_unit="pcs",
            detected_quantity=1.0,
            attributes={"artist": "Miles Davis"},
            image_url="https://example.com/kind-of-blue.jpg",
            confidence=0.98,
        )


@pytest.fixture
async def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    custom_plugins_dir.mkdir(parents=True, exist_ok=True)
    _create_vinyl_lookup_plugin(custom_plugins_dir)

    db_path = tmp_path / "test_lookup.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("CUSTOM_PLUGINS_DIR", str(custom_plugins_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")

    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()

    await configure_engine(db_url)
    await init_db()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(
            session, custom_plugins_dir=custom_plugins_dir
        )

    app = create_app()
    yield app, session_factory

    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()


def test_lookup_registry_builtins_and_custom_registration() -> None:
    reg = LookupRegistry(register_builtins=True)
    names = {p["name"] for p in reg.list_providers()}
    assert {"isbn", "filament_ean", "datasheet"} <= names

    lit_only = reg.list_providers(domain="literature")
    assert [p["name"] for p in lit_only] == ["isbn"]

    mock = _MockDiscogsProvider()
    reg.register(mock)
    assert reg.get("discogs_mock") is mock
    assert reg.unregister("discogs_mock") is True
    assert reg.get("discogs_mock") is None


def test_lookup_result_to_capture_result() -> None:
    res = LookupResult(
        found=True,
        provider="isbn",
        query="9780134685991",
        name="Effective Java",
        description="Best practices for the Java platform",
        category_slug="literature.tech",
        category_path=["Technology"],
        suggested_unit="pcs",
        detected_quantity=1.0,
        attributes={"author": "Joshua Bloch", "isbn": "9780134685991"},
        local_image_path="covers/9780134685991.jpg",
        confidence=0.95,
    )
    assert res.staged_image_url == "/uploads/covers/9780134685991.jpg"
    cap = res.to_capture_result("literature")
    assert cap.plugin_type == "literature"
    assert cap.suggested_name == "Effective Java"
    assert cap.ocr_text == "9780134685991"
    assert cap.attributes["author"] == "Joshua Bloch"
    assert cap.confidence == pytest.approx(0.95)


@pytest.mark.asyncio
async def test_builtin_provider_adapters_offline(app_env) -> None:
    _app, session_factory = app_env

    class _FakeLitSvc:
        async def lookup(self, isbn: str, **_kwargs):
            return {
                "isbn13": isbn,
                "title": "The Art of Electronics",
                "authors": ["Paul Horowitz", "Winfield Hill"],
                "cover_path": "covers/aoe.jpg",
            }

    class _FakeFilamentChain:
        async def lookup_ean(self, _session, ean: str, **_kwargs):
            return {
                "ean": ean,
                "valid": True,
                "source": "ofd_sqlite",
                "attributes": {
                    "manufacturer": "Prusa",
                    "material": "PETG",
                    "color_name": "Jet Black",
                    "net_weight_g": 1000,
                },
            }

    class _FakeDsProvider:
        async def find(self, mpn: str, manufacturer: str | None = None):
            return DatasheetLookup(
                mpn=mpn,
                url="https://example.com/ne555.pdf",
                source="digikey",
                lang="en",
            )

    async with session_factory() as session:
        isbn_p = IsbnLookupProvider(service=_FakeLitSvc())
        bad_isbn = await isbn_p.lookup(session, "not-an-isbn")
        assert bad_isbn.found is False
        ok_isbn = await isbn_p.lookup(session, "9780521809269")
        assert ok_isbn.found is True
        assert ok_isbn.name == "The Art of Electronics"
        assert ok_isbn.staged_image_url == "/uploads/covers/aoe.jpg"

        fil_p = FilamentEanLookupProvider(chain=_FakeFilamentChain())
        ok_fil = await fil_p.lookup(session, "8594173675001")
        assert ok_fil.found is True
        assert ok_fil.suggested_unit == "g"
        assert ok_fil.detected_quantity == 1000.0
        assert "Prusa" in ok_fil.name

        ds_p = DatasheetLookupProvider(provider_factory=lambda: _FakeDsProvider())
        ok_ds = await ds_p.lookup(session, "NE555P")
        assert ok_ds.found is True
        assert ok_ds.attributes["datasheet_url"] == "https://example.com/ne555.pdf"


@pytest.mark.asyncio
async def test_manifest_lookup_config_and_http_routes(app_env) -> None:
    app, _session_factory = app_env
    plugin = get_plugin_loader_service().get_plugin("vinyl")
    assert plugin is not None
    assert plugin.lookup.provider == "discogs_mock"
    assert plugin.lookup.auto_on_barcode is True
    assert plugin.capture.barcode_target == "catalog_no"

    registry = get_lookup_registry()
    registry.register(_MockDiscogsProvider())
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. Provider discovery API
            resp = await client.get("/api/v1/lookup/providers?domain=vinyl")
            assert resp.status_code == 200
            prov_names = [p["name"] for p in resp.json()["providers"]]
            assert prov_names == ["discogs_mock"]

            # 2. JSON lookup API
            resp = await client.get("/api/v1/lookup/discogs_mock?q=CL-1355")
            assert resp.status_code == 200
            data = resp.json()
            assert data["found"] is True
            assert data["name"] == "Kind of Blue"
            assert data["attributes"]["artist"] == "Miles Davis"

            # Unknown provider -> 404; empty query -> 422
            assert (await client.get("/api/v1/lookup/does_not_exist?q=abc")).status_code == 404
            assert (await client.get("/api/v1/lookup/discogs_mock?q=")).status_code == 422

            # 3. Capture page includes lookup_provider & lookup_auto in data-capture-config
            cap_page = await client.get("/items/capture?domain=vinyl")
            assert cap_page.status_code == 200
            assert "discogs_mock" in cap_page.text
            assert 'id="capture-barcode-lookup-btn"' in cap_page.text
            assert 'id="capture-lookup-form"' in cap_page.text

            # 4. HTMX lookup -> capture_review.html with prefilled item + barcode_target
            htmx_resp = await client.post(
                "/items/capture/lookup",
                data={"plugin_type": "vinyl", "query": "CL-1355"},
                headers={"HX-Request": "true"},
            )
            assert htmx_resp.status_code == 200
            assert "Kind of Blue" in htmx_resp.text
            assert "Miles Davis" in htmx_resp.text
            assert "CL-1355" in htmx_resp.text

            # 5. HTMX lookup miss -> renders error banner
            miss_resp = await client.post(
                "/items/capture/lookup",
                data={"plugin_type": "vinyl", "query": "NOTFOUND"},
                headers={"HX-Request": "true"},
            )
            assert miss_resp.status_code == 200
            assert "Release not found" in miss_resp.text
    finally:
        registry.unregister("discogs_mock")
