"""Sprint 3C: distributor APIs + regional price search (#18) and DatasheetProvider with PDF caching (#31).

All HTTP traffic is served by an ``httpx.MockTransport`` — no real network access.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from urllib.parse import parse_qs, quote

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, Role, SystemSetting, User
from app.services import AuthService, CategoryResolverService, InventoryService
from app.services.datasheet_provider import (
    DatasheetCacheError,
    DatasheetProvider,
    alldatasheet_url,
    validate_remote_url,
)
from app.services.distributors import (
    EffectiveDistributorConfig,
    search_all,
    set_transport_override,
)
from app.services.distributors.base import parse_int, parse_price
from app.services.distributors.config import SECRET_MASK, parse_shop_list
from app.services.distributors.tme import sign_tme_request
from app.services.price_search_service import PriceSearchService, extract_price

PDF_BYTES = b"%PDF-1.7\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" + b"0" * 256


# ----------------------------------------------------------------------------- mock upstreams
class Upstream:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.mouser_status = 200
        self.jlc_components: list[dict] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        host, path = request.url.host, request.url.path
        if host == "api.digikey.com" and path == "/v1/oauth2/token":
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["client_credentials"]
            return httpx.Response(200, json={"access_token": "dk-token", "expires_in": 600})
        if host == "api.digikey.com" and path == "/products/v4/search/keyword":
            assert request.headers["Authorization"] == "Bearer dk-token"
            assert request.headers["X-DIGIKEY-Locale-Site"] == "DE"
            assert request.headers["X-DIGIKEY-Locale-Currency"] == "EUR"
            body = json.loads(request.content)
            if "OBSOLETE" in body["Keywords"]:
                return httpx.Response(200, json={"Products": []})
            return httpx.Response(200, json={
                "SearchLocaleUsed": {"Currency": "EUR"},
                "Products": [{
                    "ManufacturerProductNumber": "NE555P",
                    "Manufacturer": {"Name": "Texas Instruments"},
                    "Description": {"ProductDescription": "IC OSC SINGLE TIMER 100KHZ 8-DIP"},
                    "DatasheetUrl": "https://www.ti.com/lit/ds/symlink/ne555.pdf",
                    "QuantityAvailable": 12000,
                    "UnitPrice": 0.48,
                    "ProductUrl": "https://www.digikey.de/de/products/detail/NE555P",
                    "ProductVariations": [{
                        "DigiKeyProductNumber": "296-1411-5-ND",
                        "StandardPricing": [
                            {"BreakQuantity": 10, "UnitPrice": 0.39},
                            {"BreakQuantity": 1, "UnitPrice": 0.48},
                        ],
                    }],
                }],
            })
        if host == "api.mouser.com":
            assert request.url.params["apiKey"] == "mouser-key"
            if self.mouser_status != 200:
                return httpx.Response(self.mouser_status, json={})
            return httpx.Response(200, json={"Errors": [], "SearchResults": {"Parts": [{
                "MouserPartNumber": "595-NE555P",
                "ManufacturerPartNumber": "NE555P",
                "Manufacturer": "Texas Instruments",
                "Description": "Timers & Support Products Single Prec Timer",
                "DataSheetUrl": "https://www.mouser.de/datasheet/2/405/ne555.pdf",
                "AvailabilityInStock": "8.311",
                "ProductDetailUrl": "https://www.mouser.de/ProductDetail/595-NE555P",
                "PriceBreaks": [
                    {"Quantity": 1, "Price": "0,41 €", "Currency": "EUR"},
                    {"Quantity": 100, "Price": "0,25 €", "Currency": "EUR"},
                ],
            }]}})
        if host == "api.tme.eu":
            form = parse_qs(request.content.decode())
            assert form["Token"] == ["tme-token"] and "ApiSignature" in form
            assert form["Country"] == ["DE"]
            if path.endswith("Products/Search.json"):
                return httpx.Response(200, json={"Status": "OK", "Data": {"ProductList": [{
                    "Symbol": "NE555P", "OriginalSymbol": "NE555P", "Producer": "TEXAS INSTRUMENTS",
                    "Description": "IC: peripheral circuit; astable,monostable,RC timer",
                    "ProductInformationPage": "//www.tme.eu/de/details/ne555p/",
                }]}})
            if path.endswith("Products/GetPricesAndStocks.json"):
                assert form["SymbolList[0]"] == ["NE555P"] and form["Currency"] == ["EUR"]
                return httpx.Response(200, json={"Status": "OK", "Data": {"Currency": "EUR", "ProductList": [
                    {"Symbol": "NE555P", "Amount": 4200, "PriceList": [
                        {"Amount": 5, "PriceValue": 0.31}, {"Amount": 50, "PriceValue": 0.22}]},
                ]}})
        if host == "jlcsearch.tscircuit.com":
            q = request.url.params["search"]
            comps = self.jlc_components
            if comps is None:
                comps = [] if "OBSOLETE" in q else [
                    {"lcsc": 46749, "mfr": "NE555DR", "package": "SOIC-8", "description": "Timer",
                     "stock": 50000, "price": 0.052},
                ]
            return httpx.Response(200, json={"components": comps})
        if host == "wmsc.lcsc.com":
            assert request.url.params["productCode"] == "C46749"
            return httpx.Response(200, json={"result": {"pdfUrl": "//datasheet.lcsc.com/C46749.pdf"}})
        if host in ("www.ti.com", "datasheet.lcsc.com", "www.mouser.de") and path.endswith(".pdf"):
            return httpx.Response(200, content=PDF_BYTES, headers={"content-type": "application/pdf"})
        if host == "example.com" and path == "/landing.pdf":
            return httpx.Response(200, content=b"<html>cookie wall</html>", headers={"content-type": "text/html"})
        if host == "example.com" and path == "/huge.pdf":
            return httpx.Response(200, content=PDF_BYTES, headers={"content-length": str(500 * 1024 * 1024)})
        if host == "searx.local.test":
            return httpx.Response(200, json={"results": [
                {"url": "https://www.reichelt.de/ne-555-p-12345.html", "title": "NE 555 DIP-8 Timer",
                 "content": "Timer IC, nur 0,29 € inkl. MwSt"},
                {"url": "https://www.spam-shop.biz/ne555", "title": "NE555 cheap", "content": "0,01 €"},
                {"url": "https://www.conrad.de/de/p/ne555.html", "title": "NE555 Conrad", "content": "1,49 €"},
            ]})
        return httpx.Response(404, json={"detail": f"unmocked {host}{path}"})


@pytest.fixture()
def upstream():
    up = Upstream()
    set_transport_override(httpx.MockTransport(up))
    yield up
    set_transport_override(None)


def _cfg(**kw) -> EffectiveDistributorConfig:
    base = dict(
        digikey_client_id="dk-id", digikey_client_secret="dk-secret", mouser_api_key="mouser-key",
        tme_api_token="tme-token", tme_api_secret="tme-secret",
    )
    base.update(kw)
    return EffectiveDistributorConfig(**base)


# ----------------------------------------------------------------------------- pure helpers
def test_price_and_stock_parsing() -> None:
    assert parse_price("0,41 €") == 0.41
    assert parse_price("$1,234.50") == 1234.5
    assert parse_price("1.234,50 EUR") == 1234.5
    assert parse_price(0.3) == 0.3 and parse_price("") is None
    assert parse_int("8.311") == 8311 and parse_int("1,234 In Stock") == 1234
    assert extract_price("nur 0,29 € inkl.") == (0.29, "EUR")
    assert extract_price("USD 3.10 each") == (3.10, "USD")
    assert parse_shop_list("https://www.Mouser.de, reichelt.de;tme.eu  reichelt.de") == ["mouser.de", "reichelt.de", "tme.eu"]


def test_tme_signature_matches_reference() -> None:
    url = "https://api.tme.eu/Products/Search.json"
    params = {"Token": "tok", "SearchPlain": "NE555 P", "Country": "DE", "Language": "DE"}
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params.items()))
    base = f"POST&{quote(url, safe='')}&{quote(query, safe='')}"
    expected = base64.b64encode(hmac.new(b"sec", base.encode(), hashlib.sha1).digest()).decode()
    assert sign_tme_request(url, params, "sec") == expected


# ----------------------------------------------------------------------------- distributor clients (#18)
async def test_all_providers_return_unified_schema(upstream) -> None:
    results = {r.provider: r for r in await search_all("NE555P", _cfg())}
    assert all(r.ok and r.configured for r in results.values()), results
    dk = results["digikey"].offers[0]
    assert (dk.distributor, dk.sku, dk.mpn, dk.manufacturer) == ("DigiKey", "296-1411-5-ND", "NE555P", "Texas Instruments")
    assert [b.quantity for b in dk.price_breaks] == [1, 10] and dk.currency == "EUR"
    assert dk.datasheet_url.endswith("ne555.pdf") and dk.stock == 12000
    ms = results["mouser"].offers[0]
    assert ms.unit_price == 0.41 and ms.stock == 8311 and ms.currency == "EUR"
    tme = results["tme"].offers[0]
    assert tme.unit_price == 0.31 and tme.stock == 4200 and tme.product_url == "https://www.tme.eu/de/details/ne555p/"
    lc = results["lcsc"].offers[0]
    assert lc.sku == "C46749" and lc.currency == "USD" and lc.product_url.endswith("C46749.html")
    # field contract
    assert set(dk.model_dump()) >= {"distributor", "sku", "mpn", "manufacturer", "description", "datasheet_url",
                                    "stock", "unit_price", "currency", "product_url", "price_breaks"}


async def test_unconfigured_providers_are_skipped_and_cache_hits(upstream) -> None:
    results = {r.provider: r for r in await search_all("NE555", EffectiveDistributorConfig())}
    for name in ("digikey", "mouser", "tme"):
        assert results[name].configured is False and results[name].error == "not_configured"
    assert results["lcsc"].ok and results["lcsc"].offers
    assert not any(c.url.host.startswith("api.") for c in upstream.calls)
    n = len(upstream.calls)
    await search_all("NE555", EffectiveDistributorConfig())
    assert len(upstream.calls) == n  # TTL cache


async def test_provider_http_errors_are_reported(upstream) -> None:
    upstream.mouser_status = 401
    res = {r.provider: r for r in await search_all("NE555P", _cfg(), providers=("mouser",))}
    assert res["mouser"].ok is False and "credentials rejected" in res["mouser"].error


# ----------------------------------------------------------------------------- price search (#18)
def test_regional_shop_links() -> None:
    de = PriceSearchService.build_shop_links("NE555P", EffectiveDistributorConfig(shop_country="DE"))
    domains = [s.domain for s in de]
    assert domains[:4] == ["mouser.de", "digikey.de", "reichelt.de", "conrad.de"] and "tme.eu" in domains
    assert de[2].url == "https://www.reichelt.de/index.html?ACTION=446&SEARCH=NE555P"
    us = [s.domain for s in PriceSearchService.build_shop_links("x", EffectiveDistributorConfig(shop_country="US"))]
    assert "mouser.com" in us and "reichelt.de" not in us
    custom = PriceSearchService.build_shop_links(
        "NE555", EffectiveDistributorConfig(preferred_shops=["conrad.at", "pollin.de"])
    )
    assert [s.domain for s in custom] == ["conrad.at", "pollin.de"]
    assert custom[0].url.startswith("https://www.conrad.at/")
    assert "site%3Apollin.de" in custom[1].url


async def test_searxng_backend_filters_to_preferred_shops(upstream) -> None:
    cfg = EffectiveDistributorConfig(price_search_backend="searxng", searxng_url="http://searx.local.test",
                                     preferred_shops=["reichelt.de", "conrad.de"])
    cmp = await PriceSearchService.check_prices("NE555", cfg, include_distributors=False)
    assert [h.domain for h in cmp.web_hits] == ["reichelt.de", "conrad.de"]
    assert cmp.web_hits[0].price == 0.29 and cmp.web_hits[0].currency == "EUR"
    req = next(c for c in upstream.calls if c.url.host == "searx.local.test")
    assert "site:reichelt.de" in req.url.params["q"] and req.url.params["language"] == "de-DE"


async def test_price_comparison_sorting(upstream) -> None:
    cmp = await PriceSearchService.check_prices("NE555P", _cfg())
    eur = [o for o in cmp.offers if o.currency == "EUR"]
    assert [o.unit_price for o in eur] == sorted(o.unit_price for o in eur)
    assert cmp.best_offer.distributor == "TME"
    assert cmp.offers[-1].currency == "USD"


# ----------------------------------------------------------------------------- datasheet provider (#31)
async def test_datasheet_tier1_digikey_then_lcsc_then_alldatasheet(upstream, tmp_path: Path) -> None:
    hit = await DatasheetProvider(_cfg(), tmp_path).find("NE555P")
    assert hit.source == "digikey" and hit.url == "https://www.ti.com/lit/ds/symlink/ne555.pdf"

    lc = await DatasheetProvider(EffectiveDistributorConfig(), tmp_path).find("NE555DR")
    assert lc.source == "lcsc" and lc.url == "https://datasheet.lcsc.com/C46749.pdf"
    assert lc.tried == ["lcsc"]

    legacy = await DatasheetProvider(_cfg(), tmp_path).find("OBSOLETE-UA741")
    assert legacy.url is None and legacy.fallback_url == alldatasheet_url("OBSOLETE-UA741")
    assert legacy.tried == ["digikey", "mouser", "lcsc", "alldatasheet"]


async def test_mpn_mismatch_is_not_accepted(upstream, tmp_path: Path) -> None:
    upstream.jlc_components = [{"lcsc": 1, "mfr": "LM358", "datasheet": "https://x.test/lm358.pdf"}]
    res = await DatasheetProvider(EffectiveDistributorConfig(), tmp_path).find("NE555")
    assert res.url is None and res.fallback_url


async def test_pdf_cache_validation(upstream, tmp_path: Path) -> None:
    prov = DatasheetProvider(EffectiveDistributorConfig(datasheet_max_mb=1), tmp_path)
    cached = await prov.download_pdf("https://www.ti.com/lit/ds/symlink/ne555.pdf", item_id=7, mpn="NE555P")
    assert cached.path.read_bytes().startswith(b"%PDF-") and cached.url_path.startswith("/attachments/datasheets/7_NE555P_")
    with pytest.raises(DatasheetCacheError, match="not a valid PDF"):
        await prov.download_pdf("https://example.com/landing.pdf", item_id=7)
    with pytest.raises(DatasheetCacheError, match="size limit"):
        await prov.download_pdf("https://example.com/huge.pdf", item_id=7)
    for bad in ("file:///etc/passwd", "http://127.0.0.1/x.pdf", "http://localhost/x.pdf", "http://10.0.0.5/a.pdf"):
        with pytest.raises(DatasheetCacheError):
            validate_remote_url(bad)
    assert not list(tmp_path.glob("*.part"))


# ----------------------------------------------------------------------------- integration
async def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_mode: str = "disabled"):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'b3c.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    for k in ("DIGIKEY_CLIENT_ID", "DIGIKEY_CLIENT_SECRET", "MOUSER_API_KEY", "TME_API_TOKEN", "TME_API_SECRET"):
        monkeypatch.setenv(k, "")
    get_settings.cache_clear()
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
        member = User(username="alice", display_name="Alice", role_id=roles["member"].id,
                      password_hash=AuthService.hash_secret("pass"), is_active=True)
        session.add(member)
        await session.commit()
        await session.refresh(member)
        loc = await InventoryService.create_location(session, name="Drawer A")
        timer = await InventoryService.create_item(
            session, name="NE555 Timer", user_id=member.id, storage_location_id=loc.id,
            initial_quantity=2, min_quantity=10, attributes={"mpn": "NE555P", "manufacturer": "TI"},
        )
        cap = await InventoryService.create_item(
            session, name="100nF cap", user_id=member.id, storage_location_id=loc.id, initial_quantity=50,
            attributes={"mpn": "CL10B104KB8NNNC", "datasheet_url": "https://www.mouser.de/datasheet/cl10.pdf"},
        )
        ids = {"timer": timer.id, "cap": cap.id}
    return create_app(), ids, factory


@pytest.fixture()
async def app_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream):
    app, ids, factory = await _env(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        yield c, ids, factory
    await dispose_engine()
    get_settings.cache_clear()


async def test_admin_distributors_tab_save_mask_and_clear(app_env) -> None:
    c, _, factory = app_env
    page = await c.get("/admin?tab=procurement")
    assert page.status_code == 200 and 'id="admin-tab-distributors"' in page.text
    assert "distributors-settings-form" in page.text and "distributor-test-lcsc" in page.text

    form = {"shop_country": "at", "shop_currency": "eur", "preferred_shops": "mouser.at, https://www.reichelt.at/",
            "mouser_api_key": "mouser-key", "auto_cache_datasheets": "true", "price_search_backend": "links"}
    r = await c.post("/admin/settings/distributors", data=form, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "distributors-saved-banner" in r.text
    assert "mouser-key" not in r.text and SECRET_MASK in r.text
    async with factory() as s:
        rows = {row.key: row for row in (await s.execute(select(SystemSetting))).scalars()}
    assert rows["distributors.mouser_api_key"].is_secret and rows["distributors.mouser_api_key"].value_json == "mouser-key"
    assert rows["distributors.shop_country"].value_json == "AT"
    assert rows["distributors.preferred_shops"].value_json == ["mouser.at", "reichelt.at"]

    # masked placeholder keeps the secret; clear_ wipes it
    await c.post("/admin/settings/distributors", data={**form, "mouser_api_key": SECRET_MASK})
    async with factory() as s:
        assert (await s.get(SystemSetting, "distributors.mouser_api_key")).value_json == "mouser-key"
    await c.post("/admin/settings/distributors", data={**form, "mouser_api_key": "", "clear_mouser_api_key": "true"})
    async with factory() as s:
        assert (await s.get(SystemSetting, "distributors.mouser_api_key")).value_json == ""

    bad = await c.post("/admin/settings/distributors", data={**form, "shop_country": "GER"}, headers={"HX-Request": "true"})
    assert "2-letter" in bad.text


async def test_admin_live_test_buttons(app_env) -> None:
    c, _, _ = app_env
    r = await c.post("/admin/distributors/mouser/test")
    assert "distributor-test-unconfigured" in r.text and "No API key configured" in r.text
    assert "distributor-test-ok" in (await c.post("/admin/distributors/lcsc/test")).text
    await c.post("/admin/settings/distributors", data={"shop_country": "DE", "shop_currency": "EUR", "mouser_api_key": "mouser-key"})
    ok = await c.post("/admin/distributors/mouser/test")
    assert "distributor-test-ok" in ok.text and "NE555" in ok.text
    assert (await c.post("/admin/distributors/acme/test")).status_code == 404


async def test_item_panels_find_and_cache_datasheet(app_env) -> None:
    c, ids, factory = app_env
    await c.post("/admin/settings/distributors", data={
        "shop_country": "DE", "shop_currency": "EUR", "digikey_client_id": "dk-id",
        "digikey_client_secret": "dk-secret", "auto_cache_datasheets": "true"})

    drawer = await c.get(f"/items/{ids['timer']}/drawer")
    assert 'data-testid="procurement-panel"' in drawer.text and "datasheet-find-btn" in drawer.text
    detail = await c.get(f"/items/{ids['timer']}")
    assert "ds-panel-page-" in detail.text and "check-prices-btn" in detail.text

    r = await c.post(f"/items/{ids['timer']}/datasheet/find?scope=drawer", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "datasheet-offline-badge" in r.text and "Found via digikey" in r.text
    async with factory() as s:
        item = await s.get(Item, ids["timer"])
        assert item.attributes["datasheet_url"] == "https://www.ti.com/lit/ds/symlink/ne555.pdf"
        local = item.attributes["datasheet_local"]
        assert local in item.attachments and item.attributes["datasheet_source"] == "digikey"
    pdf = await c.get(local)
    assert pdf.status_code == 200 and pdf.headers["content-type"] == "application/pdf" and pdf.content.startswith(b"%PDF-")
    assert (await c.get("/attachments/datasheets/..%2F..%2Fbeaker.db")).status_code == 404

    # URL only -> "Cache locally"
    cap_drawer = await c.get(f"/items/{ids['cap']}/drawer")
    assert "datasheet-cache-btn" in cap_drawer.text
    j = (await c.post(f"/api/v1/items/{ids['cap']}/datasheet/cache")).json()
    assert j["ok"] and j["offline"] and j["datasheet_local"].endswith(".pdf")


async def test_restock_and_price_comparison(app_env) -> None:
    c, ids, _ = app_env
    restock = await c.get("/restock")
    assert "restock-check-prices-btn" in restock.text and f"price-results-restock-{ids['timer']}" in restock.text

    r = await c.get(f"/items/{ids['timer']}/prices?scope=restock")
    assert r.status_code == 200 and 'data-testid="price-offer-row"' in r.text  # LCSC works without keys
    assert 'data-shop-domain="reichelt.de"' in r.text and "Not configured" in r.text
    web = await c.get(f"/items/{ids['timer']}/prices?web=1")
    assert "price-offer-row" not in web.text and 'data-shop-domain="mouser.de"' in web.text

    j = (await c.get(f"/api/v1/items/{ids['timer']}/prices")).json()
    assert j["country"] == "DE" and j["offers"][0]["distributor"] == "LCSC"


async def test_pcb_inspector_datasheet_hooks(app_env) -> None:
    c, ids, _ = app_env
    page = await c.get("/tools/pcb-inspector")
    assert page.status_code == 200 and "pcb-datasheet-row" in page.text and "datasheetAction" in page.text
    j = (await c.get("/api/v1/datasheets/lookup", params={"mpn": "OBSOLETE-UA741"})).json()
    assert j["url"] is None and "alldatasheet.com" in j["fallback_url"]


async def test_guest_cannot_cache_or_configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream) -> None:
    app, ids, factory = await _env(tmp_path, monkeypatch, auth_mode="local")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
            c.cookies.clear()
            assert (await c.post(f"/items/{ids['cap']}/datasheet/cache")).status_code == 403
            assert (await c.post("/admin/settings/distributors", data={"shop_country": "DE"})).status_code in (401, 403)
            # guest may search (read-only) but nothing is persisted
            r = await c.post(f"/api/v1/items/{ids['timer']}/datasheet/find")
            assert r.status_code == 200
            async with factory() as s:
                assert "datasheet_url" not in (await s.get(Item, ids["timer"])).attributes
    finally:
        await dispose_engine()
        get_settings.cache_clear()


# ============================================================================= language policy (FIX)
import zlib  # noqa: E402

from app.services.distributors import clear_cache  # noqa: E402
from app.services.pdf_language import detect_pdf_language, url_language_hint  # noqa: E402

CN_TEXT = (
    "NE555P 定时器 数据手册 本产品是一款高稳定性的精密定时电路，可用于产生精确的时间延迟或振荡。"
    "工作电压范围宽，输出电流大，适用于脉冲发生器、顺序定时和脉宽调制等应用场合。"
)
EN_TEXT = (
    "NE555 Precision Timer datasheet. The NE555 is a highly stable device for generating accurate "
    "time delays or oscillation. Additional terminals are provided for triggering or resetting."
)


def _pdf_obj(num: int, raw: bytes) -> bytes:
    comp = zlib.compress(raw)
    return (f"{num} 0 obj<</Length {len(comp)}/Filter/FlateDecode>>stream\n".encode()
            + comp + b"\nendstream\nendobj\n")


def _cid_pdf(text: str) -> bytes:
    """Identity-H style PDF: glyph codes only readable via a /ToUnicode CMap (like LCSC CN PDFs)."""
    chars = sorted(set(text))
    codes = {ch: i + 1 for i, ch in enumerate(chars)}
    bf = "\n".join(f"<{codes[c]:04X}> <{ord(c):04X}>" for c in chars)
    cmap = f"/CIDInit /ProcSet findresource begin\nbegincmap\n{len(chars)} beginbfchar\n{bf}\nendbfchar\nendcmap\nend\n"
    content = "BT /F1 12 Tf 72 720 Td [<" + "".join(f"{codes[c]:04X}" for c in text) + ">] TJ ET"
    return b"%PDF-1.7\n" + _pdf_obj(4, cmap.encode()) + _pdf_obj(5, content.encode()) + b"trailer<<>>\n%%EOF\n"


def _literal_pdf(text: str) -> bytes:
    return b"%PDF-1.4\n" + _pdf_obj(5, f"BT /F1 10 Tf 72 720 Td ({text}) Tj ET".encode()) + b"trailer<<>>\n%%EOF\n"


CN_PDF = _cid_pdf(CN_TEXT)
EN_PDF = _literal_pdf(EN_TEXT)


class LangUpstream:
    """Mouser + LCSC mocks with configurable datasheet URLs and PDF bodies."""

    def __init__(self) -> None:
        self.mouser_url = "https://www.mouser.de/datasheet/2/405/ne555.pdf"
        self.lcsc_pdf_url = "//datasheet.lcsc.com/lcsc/C46749_CN.pdf"
        self.pdfs: dict[str, bytes] = {
            "/datasheet/2/405/ne555.pdf": EN_PDF,
            "/lcsc/C46749_CN.pdf": CN_PDF,
        }
        self.downloads: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        if host == "api.mouser.com":
            return httpx.Response(200, json={"Errors": [], "SearchResults": {"Parts": [{
                "MouserPartNumber": "595-NE555P", "ManufacturerPartNumber": "NE555P",
                "Manufacturer": "Texas Instruments", "DataSheetUrl": self.mouser_url,
                "AvailabilityInStock": "10", "PriceBreaks": [],
            }]}})
        if host == "jlcsearch.tscircuit.com":
            return httpx.Response(200, json={"components": [
                {"lcsc": 46749, "mfr": "NE555P", "description": "Timer", "stock": 5, "price": 0.05}]})
        if host == "wmsc.lcsc.com":
            return httpx.Response(200, json={"result": {"pdfUrl": self.lcsc_pdf_url}})
        if path in self.pdfs:
            self.downloads.append(str(request.url))
            return httpx.Response(200, content=self.pdfs[path], headers={"content-type": "application/pdf"})
        return httpx.Response(404)


@pytest.fixture()
def lang_upstream():
    up = LangUpstream()
    set_transport_override(httpx.MockTransport(up))
    yield up
    set_transport_override(None)


@pytest.fixture()
async def lang_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang_upstream):
    app, ids, factory = await _env(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        yield c, ids, factory, lang_upstream
    await dispose_engine()
    get_settings.cache_clear()


async def _set_policy(c, policy: str, **extra) -> None:
    r = await c.post("/admin/settings/distributors", data={
        "shop_country": "DE", "shop_currency": "EUR", "datasheet_language_policy": policy, **extra})
    assert r.status_code in (200, 303)


def test_cjk_detection_and_url_heuristics() -> None:
    assert detect_pdf_language(CN_PDF) == "zh"
    assert detect_pdf_language(EN_PDF) == "en"
    assert detect_pdf_language(PDF_BYTES) is None
    assert detect_pdf_language(PDF_BYTES, "https://x.test/ne555_CN.pdf") == "zh"
    assert url_language_hint("https://x.test/NE555_EN.pdf") == "en"
    assert url_language_hint("https://x.test/ds/english/ne555.pdf") == "en"
    for zh in ("https://x.test/NE555_CN.pdf", "https://x.test/NE555_ZH.pdf", "https://x.test/NE555-中文.pdf"):
        assert url_language_hint(zh) == "zh"
    assert url_language_hint("https://x.test/ne555_enable.pdf") is None


async def test_ranking_digikey_mouser_before_lcsc_and_url_markers(lang_upstream, tmp_path: Path) -> None:
    lang_upstream.lcsc_pdf_url = "//datasheet.lcsc.com/lcsc/C46749_EN.pdf"
    look = await DatasheetProvider(_cfg(digikey_client_id="", tme_api_token=""), tmp_path).find("NE555P")
    assert [c.source for c in look.candidates] == ["mouser", "lcsc"]  # provider order wins over _EN marker
    lang_upstream.mouser_url = "https://www.mouser.de/datasheet/ne555_CN.pdf"
    clear_cache()
    prefer = await DatasheetProvider(_cfg(digikey_client_id=""), tmp_path).find("NE555P")
    assert [c.source for c in prefer.candidates] == ["lcsc", "mouser"]  # _CN demoted to last resort
    strict = await DatasheetProvider(_cfg(digikey_client_id="", datasheet_language_policy="en_only"), tmp_path).find("NE555P")
    assert [c.source for c in strict.candidates] == ["lcsc"]
    assert strict.rejected[0]["reason"] == "url_marked_non_english"


async def test_en_only_rejects_chinese_lcsc_pdf_and_falls_back(lang_env) -> None:
    c, ids, factory, up = lang_env
    up.lcsc_pdf_url = "//datasheet.lcsc.com/lcsc/C46749.pdf"  # no URL marker -> content detection needed
    up.pdfs["/lcsc/C46749.pdf"] = CN_PDF
    await _set_policy(c, "en_only")
    r = await c.post(f"/items/{ids['timer']}/datasheet/cache?scope=drawer", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "datasheet-only-non-english" in r.text
    assert "datasheet-alldatasheet-link" in r.text and "alldatasheet.com" in r.text
    async with factory() as s:
        attrs = (await s.get(Item, ids["timer"])).attributes
    assert "datasheet_url" not in attrs and "datasheet_local" not in attrs
    assert not list(get_settings().datasheets_dir.glob("*.pdf")) if get_settings().datasheets_dir.exists() else True


async def test_en_only_replaces_chinese_existing_url_with_next_provider(lang_env) -> None:
    c, ids, factory, up = lang_env
    async with factory() as s:
        it = await s.get(Item, ids["timer"])
        it.attributes = {**it.attributes, "datasheet_url": "https://datasheet.lcsc.com/lcsc/C46749_CN.pdf"}
        s.add(it)
        await s.commit()
    await _set_policy(c, "en_only", mouser_api_key="mouser-key")
    j = (await c.post(f"/api/v1/items/{ids['timer']}/datasheet/cache")).json()
    assert j["ok"] and j["offline"] and j["lookup"]["source"] == "mouser"
    assert any(r.get("lang") == "zh" for r in j["lookup"]["rejected"])
    async with factory() as s:
        attrs = (await s.get(Item, ids["timer"])).attributes
    assert attrs["datasheet_url"] == up.mouser_url and attrs.get("datasheet_lang") == "en"


async def test_prefer_en_caches_chinese_only_as_last_resort_with_badge(lang_env) -> None:
    c, ids, factory, up = lang_env
    await _set_policy(c, "prefer_en", auto_cache_datasheets="true")
    r = await c.post(f"/items/{ids['timer']}/datasheet/find?scope=drawer", headers={"HX-Request": "true"})
    assert "datasheet-offline-badge" in r.text and 'data-testid="datasheet-lang-badge"' in r.text
    async with factory() as s:
        attrs = (await s.get(Item, ids["timer"])).attributes
    assert attrs["datasheet_lang"] == "zh" and attrs["datasheet_source"] == "lcsc"
    drawer = await c.get(f"/items/{ids['timer']}/drawer")
    assert 'data-lang="zh"' in drawer.text


async def test_prefer_en_skips_chinese_pdf_when_english_exists(lang_env) -> None:
    c, ids, factory, up = lang_env
    # Mouser (higher priority) serves a CJK PDF without URL marker; LCSC serves English.
    up.pdfs["/datasheet/2/405/ne555.pdf"] = CN_PDF
    up.lcsc_pdf_url = "//datasheet.lcsc.com/lcsc/C46749.pdf"
    up.pdfs["/lcsc/C46749.pdf"] = EN_PDF
    await _set_policy(c, "prefer_en", mouser_api_key="mouser-key")
    j = (await c.post(f"/api/v1/items/{ids['timer']}/datasheet/cache")).json()
    assert j["ok"] and j["lookup"]["source"] == "lcsc" and j["datasheet_lang"] == "en"
    assert len(up.downloads) == 2  # mouser tried first, kept only as last resort


async def test_admin_language_policy_setting(lang_env) -> None:
    c, *_ = lang_env
    page = await c.get("/admin?tab=distributors")
    assert 'name="datasheet_language_policy"' in page.text and 'value="prefer_en" selected' in page.text
    await _set_policy(c, "en_only")
    assert 'value="en_only" selected' in (await c.get("/admin?tab=distributors")).text
    bad = await c.post("/admin/settings/distributors", data={"datasheet_language_policy": "zh_ok"},
                       headers={"HX-Request": "true"})
    assert "DATASHEET_LANGUAGE_POLICY" in bad.text
