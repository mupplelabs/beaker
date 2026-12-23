from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService, SettingsService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_issue20_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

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

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


async def test_issue20_mobile_bottom_nav_search_overlay_cards_and_admin_kiosk_mode(
    client: AsyncClient,
) -> None:
    # Seed location and low-stock item so Dashboard, Inventory, Locations, Restock & Drawer all render rows
    bin_resp = await client.post("/api/locations", json={"name": "Mobile Bench Bin 01"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    item_resp = await client.post(
        "/api/items",
        json={
            "name": "BC547C NPN Transistor",
            "plugin_type": "electronics",
            "category_path": ["Electronics", "Transistors"],
            "storage_location_id": bin_id,
            "initial_quantity": 2,
            "min_quantity": 10,
            "attributes": {
                "mpn": "BC547CTA",
                "manufacturer": "onsemi",
                "package": "TO-92",
                "value": "45V 100mA",
                "component_class": "transistor",
            },
        },
    )
    assert item_resp.status_code == 201
    item_id = item_resp.json()["id"]

    # 1. Global Header cleanup + Mobile Bottom Tab Bar + Fullscreen Search Trigger + viewport-fit=cover
    preset_resp = await client.post(
        "/dashboard/layout/preset",
        data={"preset": "intake_kiosk"},
        follow_redirects=False,
    )
    assert preset_resp.status_code == 303
    dash = await client.get("/")
    assert dash.status_code == 200
    html = dash.text
    assert "viewport-fit=cover" in html
    assert 'id="kiosk-mode-toggle"' not in html
    assert 'id="mobile-bottom-nav"' in html
    assert 'id="mobile-scan-qr-btn"' in html
    assert 'id="mobile-omni-trigger"' in html
    assert 'capture="environment"' in html

    # 2. Force Touch-Kiosk Mode moved to /admin (SystemSetting) + ?kiosk=1 / ?kiosk=0 override
    assert 'class="kiosk-mode"' not in html
    kiosk_query = await client.get("/?kiosk=1")
    assert 'class="kiosk-mode"' in kiosk_query.text

    admin_page = await client.get("/admin")
    assert admin_page.status_code == 200
    assert 'name="kiosk_force_touch_mode"' in admin_page.text
    assert 'inputmode="numeric"' in admin_page.text

    save_kiosk = await client.post(
        "/admin/settings/kiosk",
        data={
            "label_default_format": "62x29mm",
            "kiosk_default_theme": "dark",
            "kiosk_default_locale": "en",
            "kiosk_auto_logout_seconds": "90",
            "kiosk_force_touch_mode": "true",
        },
        headers={"HX-Request": "true"},
    )
    assert save_kiosk.status_code == 200
    assert "checked" in save_kiosk.text

    dash_forced = await client.get("/")
    assert 'class="kiosk-mode"' in dash_forced.text
    dash_override_off = await client.get("/?kiosk=0")
    assert 'class="kiosk-mode"' not in dash_override_off.text

    # 3. Responsive 2-Row Card-Stack hooks & inputmode="decimal" across Inventory, Locations, Restock & Drawer
    inv = await client.get("/inventory?domain=electronics")
    assert inv.status_code == 200
    assert "data-table-cards" in inv.text
    assert "td-card-main" in inv.text
    assert "td-card-stock" in inv.text
    assert "td-card-bin" in inv.text
    assert "td-card-actions" in inv.text

    loc_detail = await client.get(f"/locations/{bin_id}")
    assert loc_detail.status_code == 200
    assert "loc-stock-card-row" in loc_detail.text
    assert 'inputmode="decimal"' in loc_detail.text

    restock = await client.get("/restock")
    assert restock.status_code == 200
    assert "data-table-restock" in restock.text
    assert 'inputmode="decimal"' in restock.text

    drawer = await client.get(f"/items/{item_id}/drawer")
    assert drawer.status_code == 200
    assert f'href="/items/{item_id}?edit=1"' in drawer.text
    assert 'class="drawer-sticky-footer"' in drawer.text

    detail_edit = await client.get(f"/items/{item_id}?edit=1")
    assert detail_edit.status_code == 200
    assert 'inputmode="decimal"' in detail_edit.text

    # 4. CSS verification: safe-area-inset-bottom, 90dvh bottom-sheets, and 48px touch targets
    css = (await client.get("/static/css/beaker.css")).text
    assert "env(safe-area-inset-bottom" in css
    assert "max-block-size: 90dvh" in css
    assert "--touch-min: 48px" in css
    assert "background: var(--bg-primary);" in css
    assert "position: sticky;" in css

    # 5. Slim Mobile Header + Dashboard & Inventory (/inventory and /items) mobile decluttering
    assert 'id="topbar-capture-btn"' in html
    capture_btn_pos = html.index('id="topbar-capture-btn"')
    capture_btn_snippet = html[capture_btn_pos : capture_btn_pos + 160]
    assert "hide-on-mobile" in capture_btn_snippet
    assert 'class="page-subtitle hide-on-mobile"' in html
    assert 'class="kpi-sub hide-on-mobile"' in html

    items_alias = await client.get("/items")
    assert items_alias.status_code == 200
    assert 'id="inventory-mobile-filter-btn"' in items_alias.text
    assert 'id="inventory-mobile-filter-sheet"' in items_alias.text
    assert "inventoryFilterSheet(" in items_alias.text

    # 6. Mobile 2-Tab Component Review Inspector (< 1/X > switcher, Details / Image & Boxes tabs, +/- qty)
    review_resp = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "2x TL072CP DIP-8 op-amp", "storage_location_id": str(bin_id)},
        headers={"HX-Request": "true"},
    )
    assert review_resp.status_code == 200
    rev_html = review_resp.text
    assert 'id="mobile-inspector-box-switcher"' in rev_html
    assert 'id="mobile-inspector-tabs"' in rev_html
    assert 'id="mobile-inspector-tab-details"' in rev_html
    assert 'id="mobile-inspector-tab-image"' in rev_html
    assert 'data-mobile-tab="details"' in rev_html
    assert 'id="inspector-confidence-pill-btn"' in rev_html
    assert 'id="mobile-telemetry-popover"' in rev_html
    assert 'class="mobile-footprint-disclosure show-on-mobile-only"' in rev_html
    assert 'data-testid="inspector-qty-stepper-0"' in rev_html
    assert "stepItemQuantity(0, -1)" in rev_html
    assert "stepItemQuantity(0, 1)" in rev_html

    # 7. Mockup decluttering hooks on Dashboard & Inventory
    assert "dashboard-homelab-pill" in html
    assert "capture-mobile-quick-badge" in html
    assert "Filter (0)" in items_alias.text
    assert "inventory-sheet-reset-link" in items_alias.text

    # 8. Compact 2-Row Mobile Global Resume Banner & Top-Right Alert Dismiss Buttons
    dash_with_resume_and_flash = await client.get("/?batch_created=2")
    assert dash_with_resume_and_flash.status_code == 200
    resume_html = dash_with_resume_and_flash.text
    assert 'id="review-resume-global-bar"' in resume_html
    assert 'id="review-resume-dismiss-btn"' in resume_html
    assert 'aria-label="Dismiss"' in resume_html
    assert 'title="Dismiss"' in resume_html
    assert "Component Review Inspector paused (" in resume_html
    assert '<span class="hide-on-mobile"> — view &amp; edits saved</span>)' in resume_html
    assert '<span class="show-on-mobile-only">Return to Inspector</span>' in resume_html
    assert "alert-banner-close-btn" in resume_html

    js = (await client.get("/static/js/beaker.js")).text
    assert "window.enhanceBeakerAlertBanners" in js
    assert "window.dismissBeakerAlertBanner" in js


async def test_mobile_inventory_domain_strip_and_bottom_nav_persistence(client: AsyncClient) -> None:
    # 1. All 4 active domains appear in mobile strip with no global "all" tab
    lit_resp = await client.get("/inventory?domain=literature")
    assert lit_resp.status_code == 200
    lit_html = lit_resp.text
    assert 'data-testid="inventory-mobile-domain-strip"' in lit_html
    assert 'href="/inventory?domain=all"' not in lit_html
    for dom in ("electronics", "filament", "fasteners", "literature"):
        assert f'data-domain="{dom}"' in lit_html

    # Active domain is marked with aria-current="page" and is-active; bottom nav preserves active domain
    assert 'class="inventory-mobile-domain-pill is-active"\n        aria-current="page"\n        data-domain="literature"' in lit_html
    assert 'id="mobile-nav-inventory"\n      href="/inventory?domain=literature"' in lit_html
    assert 'data-has-explicit-domain="1"' in lit_html

    # 2. Disabling a plugin in SettingsService hides it from both mobile strip and desktop tabs
    session_factory = get_session_factory()
    async with session_factory() as session:
        await SettingsService.set_plugin_enabled(session, domain="fasteners", enabled=False)

    fil_resp = await client.get("/inventory?domain=filament")
    assert fil_resp.status_code == 200
    fil_html = fil_resp.text
    assert 'data-domain="fasteners"' not in fil_html
    assert 'href="/inventory?domain=fasteners"' not in fil_html
    assert 'data-enabled-domains="electronics,filament,literature"' in fil_html
    assert 'id="mobile-nav-inventory"\n      href="/inventory?domain=filament"' in fil_html
    assert 'data-testid="filament-subtabs"' in fil_html
