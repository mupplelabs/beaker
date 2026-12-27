from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AuthService, InventoryService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_shell_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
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


async def test_app_shell_sidebar_kiosk_toggle_and_workbench_drawer(client: AsyncClient) -> None:
    resp = await client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Top App-Shell controls: Omni-Search, Mobile Bottom Nav, QR modal, Workbench Tools, Admin gear
    assert 'id="omni-search-input"' in html
    assert 'id="kiosk-mode-toggle"' not in html
    assert 'id="mobile-bottom-nav"' in html
    assert 'id="mobile-omni-trigger"' in html
    assert 'id="sidebar-collapse-btn"' in html
    assert 'id="workbench-tools-drawer"' in html
    assert 'x-data="resistorCalculator"' in html
    assert 'id="item-detail-drawer"' in html
    assert 'href="/admin"' in html

    # Collapsible left sidebar with pre-paint collapse/boot attributes and Electronics active filter
    assert 'id="app-left-sidebar"' in html
    assert "beaker_sidebar_collapsed" in html
    assert "data-sidebar-collapsed" in html
    assert "data-app-booting" in html
    assert 'href="/inventory?domain=electronics"' in html
    assert "Filaments" in html
    assert "Fasteners" in html
    assert "Literature" in html
    assert "Projects &amp; BOMs" in html or "Projects & BOMs" in html
    assert "Phase 2" in html
    assert "Phase 3" in html

    # Strict Offline-First check across new routes
    for path in ("/", "/inventory", "/locations", "/items/capture", "/projects"):
        page = await client.get(path)
        assert page.status_code == 200
        body = page.text
        assert "https://cdn." not in body
        assert "https://unpkg.com" not in body
        assert "https://fonts.googleapis.com" not in body


async def test_dashboard_four_kpis_omni_search_and_master_detail_drawers(client: AsyncClient) -> None:
    # Create parent rack + child SMD bin
    rack_resp = await client.post(
        "/locations/create",
        data={"name": "Workbench Rack 1", "description": "North wall"},
        follow_redirects=False,
    )
    assert rack_resp.status_code == 303
    rack_id = int(rack_resp.headers["location"].rsplit("/", 1)[-1])

    bin_resp = await client.post(
        "/locations/create",
        data={"name": "SMD Drawer 04", "parent_id": str(rack_id), "description": "Op-Amps & Logic"},
        follow_redirects=False,
    )
    assert bin_resp.status_code == 303
    bin_id = int(bin_resp.headers["location"].rsplit("/", 1)[-1])

    # Create component in child bin (below min_quantity to trigger low-stock alert)
    create_item = await client.post(
        "/items/create",
        data={
            "name": "LM358 Dual Op-Amp",
            "description": "Low-power dual operational amplifier",
            "category_path_str": "Electronics > Integrated Circuits",
            "approve_new_category": "true",
            "unit": "pcs",
            "min_quantity": "10",
            "storage_location_id": str(bin_id),
            "initial_quantity": "4",
            "attr_value": "Dual Op-Amp",
            "attr_package": "SOIC-8",
            "attr_footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
            "attr_mpn": "LM358DR",
            "attr_manufacturer": "Texas Instruments",
        },
        follow_redirects=False,
    )
    assert create_item.status_code == 303
    item_id = int(create_item.headers["location"].rsplit("/", 1)[-1])

    # 1. Verify Root Dashboard 4 KPI cards & modular Workshop-Daily / Intake-Kiosk workspace
    dash = await client.get("/")
    assert dash.status_code == 200
    dhtml = dash.text
    assert "Tracked Parts" in dhtml
    assert "Storage Bins" in dhtml
    assert "Restock Alerts" in dhtml
    assert "Offline Footprints" in dhtml
    assert "Recent &amp; Low Stock Items" in dhtml or "Recent & Low Stock Items" in dhtml
    assert "LM358 Dual Op-Amp" in dhtml

    preset_resp = await client.post(
        "/dashboard/layout/preset",
        data={"preset": "intake_kiosk"},
        follow_redirects=False,
    )
    assert preset_resp.status_code == 303
    dhtml_intake = (await client.get("/")).text
    assert "Component Capture" in dhtml_intake
    assert 'class="capture-step1-card"' in dhtml_intake

    # Direct HTMX -1 / +1 booking on Dashboard row
    adj_dash = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(bin_id),
            "delta": "1",
            "view_mode": "dashboard_row",
        },
        headers={"HX-Request": "true"},
    )
    assert adj_dash.status_code == 200
    assert f'id="dash-item-row-{item_id}"' in adj_dash.text
    assert "5 pcs" in adj_dash.text

    # 2. Verify Global HTMX Omni-Search for both BKR:LOC:<id> and MPN/Name
    omni_loc = await client.get(f"/omni-search?q=BKR:LOC:{bin_id}")
    assert omni_loc.status_code == 200
    assert "SMD Drawer 04" in omni_loc.text
    assert f"BKR:LOC:{bin_id}" in omni_loc.text

    omni_mpn = await client.get("/omni-search?q=LM358DR")
    assert omni_mpn.status_code == 200
    assert "LM358 Dual Op-Amp" in omni_mpn.text
    assert f"openItemDrawer({item_id})" in omni_mpn.text

    # 3. Verify Dedicated Master-Detail Inventory View & HTMX row booking
    inv = await client.get("/inventory?domain=electronics")
    assert inv.status_code == 200
    assert "LM358 Dual Op-Amp" in inv.text
    assert "LM358DR" in inv.text

    adj_inv = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(bin_id),
            "delta": "2",
            "view_mode": "inventory_row",
        },
        headers={"HX-Request": "true"},
    )
    assert adj_inv.status_code == 200
    assert f'id="inv-item-row-{item_id}"' in adj_inv.text
    assert "7 pcs" in adj_inv.text

    # 4. Verify optimized Slide-Over Item Detail Drawer (72px thumb, stock bar, location card, 2-col spec grid, sticky QR footer)
    drawer = await client.get(f"/items/{item_id}/drawer")
    assert drawer.status_code == 200
    assert 'class="drawer-thumb-72"' in drawer.text
    assert 'class="drawer-stock-bar"' in drawer.text
    assert 'class="drawer-location-card"' in drawer.text
    assert 'class="drawer-spec-grid"' in drawer.text
    assert 'title="Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"' in drawer.text
    assert 'class="drawer-sticky-footer"' in drawer.text
    assert 'class="drawer-qr-mini"' in drawer.text
    assert "<svg" in drawer.text
    assert "LM358 Dual Op-Amp" in drawer.text
    assert "LM358DR" in drawer.text
    assert "Workbench Rack 1 › SMD Drawer 04" in drawer.text
    assert "Pick-by-Light" in drawer.text
    assert "disabled" in drawer.text
    assert "Open Full View ↗" in drawer.text

    adj_drawer = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(bin_id),
            "delta": "-1",
            "view_mode": "item_drawer",
        },
        headers={"HX-Request": "true"},
    )
    assert adj_drawer.status_code == 200
    assert "LM358 Dual Op-Amp" in adj_drawer.text
    assert ">6<" in adj_drawer.text.replace(" ", "").replace("\n", "")

    # 5. Verify Master-Detail Storage Locations Tree & HTMX Detail Pane Swap
    locs_page = await client.get(f"/locations?selected={bin_id}")
    assert locs_page.status_code == 200
    assert "Workbench Rack 1" in locs_page.text
    assert "SMD Drawer 04" in locs_page.text
    assert 'id="location-detail-pane"' in locs_page.text

    loc_pane = await client.get(
        f"/locations/{bin_id}",
        headers={"HX-Request": "true", "HX-Target": "location-detail-pane"},
    )
    assert loc_pane.status_code == 200
    assert "SMD Drawer 04" in loc_pane.text
    assert "LM358 Dual Op-Amp" in loc_pane.text
    assert "Pick-by-Light" in loc_pane.text

    # 6. Verify /items/capture 2-step flow: centered Step 1 card -> full-width Step 2 inspector
    cap = await client.get("/items/capture")
    assert cap.status_code == 200
    assert 'class="capture-step1-card"' in cap.text
    assert 'class="capture-review-workspace"' not in cap.text
    assert 'id="capture-review-stage"' in cap.text

    quick_post = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "10x 4.7k 0805 SMD resistor 1%", "storage_location_id": str(bin_id)},
    )
    assert quick_post.status_code == 200
    assert 'id="capture-review-stage"' in quick_post.text
    assert 'class="capture-review-workspace"' in quick_post.text
    assert 'class="capture-step1-card"' not in quick_post.text
    assert "0805" in quick_post.text
