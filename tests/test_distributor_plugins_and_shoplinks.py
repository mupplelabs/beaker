"""Tests for activatable DistributorLoaderService API plugins & configurable Direct Shop Links."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Role, SystemSetting, User
from app.services import AuthService, CategoryResolverService, InventoryService
from app.services.datasheet_provider import DatasheetProvider
from app.services.distributors import (
    CUSTOM_SHOP_LINKS_KEY,
    DEFAULT_SHOP_LINKS,
    DISTRIBUTOR_STATES_KEY,
    DistributorLoaderService,
    EffectiveDistributorConfig,
    get_distributor_loader_service,
    search_all,
    set_transport_override,
)
from app.services.price_search_service import PriceSearchService


def _write_mock_plugin(
    root: Path,
    *,
    plugin_id: str = "mockdist",
    requires_key: bool = True,
    supports_datasheet: bool = True,
    enabled_by_default: bool = True,
) -> Path:
    bundle = root / plugin_id
    bundle.mkdir(parents=True, exist_ok=True)
    cred_yaml = (
        "credential_fields:\n"
        "  - env_key: MOCKDIST_API_KEY\n"
        "    label: Mock API Key\n"
        "    is_secret: true\n"
        if requires_key
        else "credential_fields: []\n"
    )
    (bundle / "distributor.yaml").write_text(
        f"id: {plugin_id}\n"
        f"name: Mock Electronics API\n"
        f"description: Custom user API distributor plugin for testing\n"
        f"enabled_by_default: {'true' if enabled_by_default else 'false'}\n"
        f"supports_datasheet: {'true' if supports_datasheet else 'false'}\n"
        f"{cred_yaml}"
        f"countries: [DE, AT, CH]\n"
        f"currency: EUR\n",
        encoding="utf-8",
    )
    (bundle / "provider.py").write_text(
        "from app.services.distributors.base import DistributorOffer, PriceBreak, ProviderTestOutcome\n\n"
        "CALL_LOG = []\n\n"
        "async def search(query, settings):\n"
        "    CALL_LOG.append(('search', query, settings.get_credential('MOCKDIST_API_KEY')))\n"
        "    return [\n"
        "        DistributorOffer(\n"
        "            distributor='Mock Electronics API',\n"
        "            sku='MOCK-555',\n"
        "            mpn=query.upper(),\n"
        "            manufacturer='Texas Instruments',\n"
        "            description='Precision Timer',\n"
        "            datasheet_url='https://mockdist.example/ds/ne555_en.pdf',\n"
        "            stock=420,\n"
        "            unit_price=0.19,\n"
        "            currency='EUR',\n"
        "            product_url='https://mockdist.example/p/MOCK-555',\n"
        "            price_breaks=[PriceBreak(quantity=1, unit_price=0.19)],\n"
        "        )\n"
        "    ]\n\n"
        "async def test_connection(settings):\n"
        "    CALL_LOG.append(('test', settings.get_credential('MOCKDIST_API_KEY')))\n"
        "    return ProviderTestOutcome(\n"
        f"        provider='{plugin_id}', ok=True, configured=True, message='Mock API ready'\n"
        "    )\n",
        encoding="utf-8",
    )
    return bundle


# --------------------------------------------------------------------------- 1. DistributorLoaderService
async def test_distributor_loader_discovers_builtin_and_custom_mock_plugin(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom_distributors"
    custom_dir.mkdir()
    loader = DistributorLoaderService(custom_dir=custom_dir)

    # Built-in API plugins only (no pure web-link shops as plugins)
    assert loader.plugin_ids() == ("digikey", "mouser", "tme", "lcsc")
    for pid in ("digikey", "mouser", "tme", "lcsc"):
        plug = loader.get_plugin(pid)
        assert plug is not None and not plug.is_custom
        assert plug.currency in ("EUR", "USD") and len(plug.countries) >= 3
    assert loader.get_plugin("conrad") is None
    assert loader.get_plugin("reichelt") is None

    # Hot-load custom user plugin from tmp_path/custom_distributors/
    _write_mock_plugin(custom_dir, plugin_id="mockdist", requires_key=True)
    reloaded = loader.reload_plugins()
    assert "mockdist" in [p.id for p in reloaded]
    mock_plug = loader.get_plugin("mockdist")
    assert mock_plug is not None and mock_plug.is_custom and mock_plug.supports_datasheet
    assert mock_plug.credential_fields[0].env_key == "MOCKDIST_API_KEY"

    # Unconfigured -> provider.py search() and test_connection() are NOT invoked
    unconfigured_cfg = EffectiveDistributorConfig()
    res_unconf = await mock_plug.search("NE555P", unconfigured_cfg)
    assert not res_unconf.configured and res_unconf.error == "not_configured"
    outcome_unconf = await mock_plug.test_connection(unconfigured_cfg)
    assert not outcome_unconf.ok and not outcome_unconf.configured

    # Configured -> invokes custom provider.py search(query, settings) and test_connection(settings)
    configured_cfg = EffectiveDistributorConfig(credentials={"MOCKDIST_API_KEY": "secret-123"})
    res_ok = await mock_plug.search("NE555P", configured_cfg)
    assert res_ok.ok and res_ok.configured and len(res_ok.offers) == 1
    assert res_ok.offers[0].sku == "MOCK-555" and res_ok.offers[0].unit_price == 0.19
    outcome_ok = await mock_plug.test_connection(configured_cfg)
    assert outcome_ok.ok and outcome_ok.message == "Mock API ready"


# --------------------------------------------------------------------------- 2. Disabled & unconfigured providers skipped
async def test_disabled_providers_strictly_skipped_in_prices_and_datasheets(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom_distributors"
    _write_mock_plugin(custom_dir, plugin_id="mockdist", requires_key=True, supports_datasheet=True)
    loader = DistributorLoaderService(custom_dir=custom_dir)

    http_calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "jlcsearch.tscircuit.com":
            return httpx.Response(
                200,
                json={
                    "components": [
                        {
                            "lcsc": 46749,
                            "mfr": "NE555P",
                            "datasheet": "https://datasheet.lcsc.com/en_ne555p.pdf",
                            "stock": 1000,
                            "price": 0.08,
                        }
                    ]
                },
            )
        return httpx.Response(500, json={"error": "unexpected network call"})

    set_transport_override(httpx.MockTransport(_handler))
    try:
        # Both lcsc (no-key) and mockdist (configured!) are disabled -> ZERO calls to either
        cfg = EffectiveDistributorConfig(
            credentials={"MOCKDIST_API_KEY": "valid-key"},
            provider_states={
                "digikey": False,
                "mouser": False,
                "tme": False,
                "lcsc": False,
                "mockdist": False,
            },
        )
        cmp = await PriceSearchService.check_prices("NE555P", cfg, loader=loader)
        assert cmp.providers == []
        assert cmp.offers == []
        assert http_calls == []

        ds_lookup = await DatasheetProvider(cfg, tmp_path / "ds", loader=loader).find("NE555P")
        assert ds_lookup.url is None
        assert ds_lookup.tried == ["alldatasheet"]
        assert http_calls == []

        # Enable ONLY mockdist; keep lcsc disabled and mouser enabled-but-unconfigured
        cfg_partial = EffectiveDistributorConfig(
            credentials={"MOCKDIST_API_KEY": "valid-key"},
            provider_states={
                "digikey": False,
                "mouser": True,  # enabled, but missing MOUSER_API_KEY -> must NOT be called
                "tme": False,
                "lcsc": False,  # disabled -> strictly skipped
                "mockdist": True,  # enabled & configured -> called!
            },
        )
        cmp_partial = await PriceSearchService.check_prices("NE555P", cfg_partial, loader=loader)
        assert [o.distributor for o in cmp_partial.offers] == ["Mock Electronics API"]
        assert http_calls == []  # neither LCSC nor Mouser HTTP endpoints were touched

        ds_partial = await DatasheetProvider(cfg_partial, tmp_path / "ds", loader=loader).find("NE555P")
        assert ds_partial.source == "mockdist"
        assert ds_partial.url == "https://mockdist.example/ds/ne555_en.pdf"
        assert ds_partial.tried == ["mockdist"]
    finally:
        set_transport_override(None)


# --------------------------------------------------------------------------- 4. Conrad Elektronik default shop link
def test_conrad_elektronik_present_in_default_shop_links() -> None:
    by_id = {entry.id: entry for entry in DEFAULT_SHOP_LINKS}
    assert {"mouser", "digikey", "reichelt", "conrad", "tme", "lcsc"} <= set(by_id)

    conrad = by_id["conrad"]
    assert conrad.name == "Conrad Elektronik"
    assert conrad.domain == "conrad.de"
    assert conrad.country == "DE"
    assert conrad.search_url_template == "https://www.conrad.de/de/search.html?search={query}"
    assert conrad.enabled is True

    links = PriceSearchService.build_shop_links("NE555 DIP", EffectiveDistributorConfig())
    conrad_link = next(link for link in links if link.domain == "conrad.de")
    assert conrad_link.shop == "Conrad Elektronik"
    assert conrad_link.url == "https://www.conrad.de/de/search.html?search=NE555+DIP"


# --------------------------------------------------------------------------- 3. End-to-end /admin + /restock + Drawer integration
@pytest.fixture()
async def integration_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'dist_plugins.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    for k in ("DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET", "MOUSER_API_KEY", "TME_API_TOKEN", "TME_API_SECRET"):
        monkeypatch.setenv(k, "")

    get_settings.cache_clear()
    get_distributor_loader_service.cache_clear()

    def _mock_http(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jlcsearch.tscircuit.com":
            return httpx.Response(
                200,
                json={"components": [{"lcsc": 46749, "mfr": "ATMEGA328P", "stock": 250, "price": 1.45}]},
            )
        return httpx.Response(404, json={"detail": "unmocked"})

    set_transport_override(httpx.MockTransport(_mock_http))
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
        member = User(
            username="maker",
            display_name="Maker",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        session.add(member)
        await session.commit()
        await session.refresh(member)
        loc = await InventoryService.create_location(session, name="Regal 1")
        mcu = await InventoryService.create_item(
            session,
            name="ATmega328P-PU",
            user_id=member.id,
            storage_location_id=loc.id,
            initial_quantity=1,
            min_quantity=5,
            attributes={"mpn": "ATMEGA328P-PU"},
        )
        item_id = mcu.id

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield client, item_id, factory, data_dir

    set_transport_override(None)
    await dispose_engine()
    get_distributor_loader_service.cache_clear()
    get_settings.cache_clear()


async def test_admin_reload_toggle_and_shop_link_crud_filtering_in_restock_and_drawer(
    integration_env,
) -> None:
    client, item_id, factory, data_dir = integration_env

    # 1. Verify /admin renders built-in API plugins, status badges, and Conrad Elektronik default shop link
    admin_page = await client.get("/admin?tab=distributors")
    assert admin_page.status_code == 200
    assert "Distributor-Plugins neu laden" in admin_page.text
    assert "+ Lieblingshändler hinzufügen" in admin_page.text
    assert 'data-testid="shop-link-row-conrad"' in admin_page.text
    assert "https://www.conrad.de/de/search.html?search={query}" in admin_page.text
    assert 'data-distributor-status="active"' in admin_page.text  # LCSC
    assert 'data-distributor-status="not_configured"' in admin_page.text  # DigiKey/Mouser/TME

    # 2. Drop a custom plugin into data/custom_distributors/ and click "Distributor-Plugins neu laden"
    _write_mock_plugin(data_dir / "custom_distributors", plugin_id="berryapi", requires_key=False)
    reload_resp = await client.post("/admin/distributors/reload", headers={"HX-Request": "true"})
    assert reload_resp.status_code == 200
    assert 'data-testid="distributor-row-berryapi"' in reload_resp.text
    assert "Mock Electronics API" in reload_resp.text

    # Live-test the newly hot-loaded custom plugin
    test_resp = await client.post("/admin/distributors/berryapi/test")
    assert test_resp.status_code == 200 and "Mock API ready" in test_resp.text

    # 3. Disable LCSC API plugin -> verify persisted in SystemSetting and skipped in price checks
    toggle_resp = await client.post(
        "/admin/distributors/lcsc/toggle",
        data={"enabled": "false"},
        headers={"HX-Request": "true"},
    )
    assert toggle_resp.status_code == 200
    assert 'data-distributor-status="disabled"' in toggle_resp.text

    async with factory() as s:
        states_row = await s.get(SystemSetting, DISTRIBUTOR_STATES_KEY)
        per_row = await s.get(SystemSetting, "distributor.lcsc.enabled")
        assert states_row is not None and states_row.value_json["lcsc"] is False
        assert per_row is not None and per_row.value_json is False

    prices_json = (await client.get(f"/api/v1/items/{item_id}/prices")).json()
    active_provider_ids = [p["provider"] for p in prices_json["providers"]]
    assert "lcsc" not in active_provider_ids
    assert "berryapi" in active_provider_ids
    assert [o["distributor"] for o in prices_json["offers"]] == ["Mock Electronics API"]

    # 4. Shop-Link CRUD: Add favorite shop (BerryBase), disable Reichelt, delete TME
    bad_add = await client.post(
        "/admin/distributors/shop-links",
        data={
            "name": "Broken Shop",
            "domain": "broken.de",
            "country": "DE",
            "search_url_template": "https://broken.de/search?q=no_placeholder",
        },
        headers={"HX-Request": "true"},
    )
    assert "{query}" in bad_add.text

    add_resp = await client.post(
        "/admin/distributors/shop-links",
        data={
            "name": "BerryBase",
            "domain": "https://www.berrybase.de/",
            "country": "de",
            "search_url_template": "https://www.berrybase.de/search?sSearch={query}",
        },
        headers={"HX-Request": "true"},
    )
    assert add_resp.status_code == 200
    assert 'data-testid="shop-link-row-berrybase"' in add_resp.text

    await client.post(
        "/admin/distributors/shop-links/reichelt/toggle",
        data={"enabled": "false"},
        headers={"HX-Request": "true"},
    )
    await client.post(
        "/admin/distributors/shop-links/tme/delete",
        headers={"HX-Request": "true"},
    )

    async with factory() as s:
        links_row = await s.get(SystemSetting, CUSTOM_SHOP_LINKS_KEY)
        assert links_row is not None
        saved_by_id = {entry["id"]: entry for entry in links_row.value_json}
        assert "berrybase" in saved_by_id and saved_by_id["berrybase"]["domain"] == "berrybase.de"
        assert saved_by_id["reichelt"]["enabled"] is False
        assert "tme" not in saved_by_id
        assert saved_by_id["conrad"]["enabled"] is True

    # 5. Verify filtering in /restock, /items/{id}/prices, and Item-Detail-Drawer
    restock_html = (await client.get("/restock")).text
    assert 'data-shop-domain="conrad.de"' in restock_html
    assert "https://www.conrad.de/de/search.html?search=ATMEGA328P-PU" in restock_html
    assert 'data-shop-domain="berrybase.de"' in restock_html
    assert "https://www.berrybase.de/search?sSearch=ATMEGA328P-PU" in restock_html
    assert 'data-shop-domain="reichelt.de"' not in restock_html
    assert 'data-shop-domain="tme.eu"' not in restock_html

    drawer_html = (await client.get(f"/items/{item_id}/drawer")).text
    assert 'data-shop-domain="conrad.de"' in drawer_html
    assert 'data-shop-domain="berrybase.de"' in drawer_html
    assert 'data-shop-domain="reichelt.de"' not in drawer_html

    price_partial_html = (await client.get(f"/items/{item_id}/prices?scope=restock")).text
    assert 'data-shop-domain="conrad.de"' in price_partial_html
    assert 'data-shop-domain="berrybase.de"' in price_partial_html
    assert 'data-shop-domain="reichelt.de"' not in price_partial_html
    assert 'data-shop-domain="tme.eu"' not in price_partial_html
