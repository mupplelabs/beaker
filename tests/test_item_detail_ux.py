from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    await AiJobService.clear_all_jobs()
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_item_detail_ux.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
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

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


async def test_item_detail_stock_ux_empty_and_assigned_states(client: AsyncClient) -> None:
    bin_a = (await client.post("/api/locations", json={"name": "Fach A1"})).json()
    bin_b = (await client.post("/api/locations", json={"name": "Fach B2"})).json()

    # Create unassigned item (empty stock state)
    created = (
        await client.post(
            "/api/items",
            json={
                "name": "BC547B NPN Transistor",
                "description": "Kleinsignaltransistor",
                "category_path": ["Electronics", "Transistors"],
                "unit": "pcs",
                "min_quantity": 10,
                "initial_quantity": 0,
                "attributes": {
                    "mpn": "BC547B",
                    "package": "TO-92",
                },
            },
        )
    ).json()
    item_id = created["id"]

    # 1. Empty State (DE): directly shows 'Lagerfach zuweisen' with 'Menge' and 'Einlagern'
    empty_res = await client.get(f"/items/{item_id}")
    assert empty_res.status_code == 200
    emain = empty_res.text.split("<main", 1)[1].split("</main>", 1)[0]
    assert "Lagerfach zuweisen" in emain
    assert 'id="assign-first-loc"' in emain
    assert 'id="assign-first-qty"' in emain
    assert "Menge" in emain
    assert "Einlagern" in emain
    assert 'id="assign-another-loc-btn"' not in emain
    assert "+ Weiterem Lagerfach zuweisen" not in emain
    assert "In weiterem Fach einlagern / anpassen" not in emain
    assert "Delta (+/−)" not in emain
    assert "Startbestand" not in emain

    # 2. Assign initial bin via form POST
    assign_res = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(bin_a["id"]),
            "delta": "15",
        },
        headers={"referer": f"http://testserver/items/{item_id}"},
        follow_redirects=True,
    )
    assert assign_res.status_code == 200
    amain = assign_res.text.split("<main", 1)[1].split("</main>", 1)[0]

    # Column header is 'Aktueller Bestand' (DE), not 'Startbestand'
    assert "Aktueller Bestand" in amain
    assert "Startbestand" not in amain
    assert "Fach A1" in amain
    assert 'id="assign-another-loc-btn"' in amain
    assert "+ Weiterem Lagerfach zuweisen" in amain

    # Already-assigned bin_a is excluded from '#add-stock-loc', while bin_b is offered
    select_part = amain.split('id="add-stock-loc"', 1)[1].split("</select>", 1)[0]
    assert f'value="{bin_b["id"]}"' in select_part
    assert f'value="{bin_a["id"]}"' not in select_part

    # Check EN translation of CURRENT STOCK & + Assign to Another Location
    await client.get("/lang/en")
    en_res = await client.get(f"/items/{item_id}")
    assert en_res.status_code == 200
    en_main = en_res.text.split("<main", 1)[1].split("</main>", 1)[0]
    assert "Current Stock" in en_main
    assert "Initial Stock" not in en_main
    assert "+ Assign to Another Location" in en_main
    await client.get("/lang/de")

    # 3. Adjust stock via -1 and inline custom delta, then assign second bin
    await client.post(
        "/stocks/adjust",
        data={"item_id": str(item_id), "storage_location_id": str(bin_a["id"]), "delta": "-1"},
    )
    await client.post(
        "/stocks/adjust",
        data={"item_id": str(item_id), "storage_location_id": str(bin_a["id"]), "delta": "6"},
    )
    await client.post(
        "/stocks/adjust",
        data={"item_id": str(item_id), "storage_location_id": str(bin_b["id"]), "delta": "5"},
    )

    after_both = await client.get(f"/items/{item_id}?lang=de")
    assert after_both.status_code == 200
    assert "25 pcs" in after_both.text
    assert "Alle vorhandenen Lagerfächer sind diesem Bauteil bereits zugewiesen." in after_both.text


async def test_inline_edit_drawer_full_view_hide_and_footprint_picker(client: AsyncClient) -> None:
    fp_search = await client.get("/api/footprints/search?q=0805&limit=5")
    assert fp_search.status_code == 200
    fps = fp_search.json()["footprints"]
    chosen_fp_id = fps[0]["id"] if fps else "Resistor_SMD:R_0805_2012Metric"

    created = (
        await client.post(
            "/api/items",
            json={
                "name": "10k SMD Widerstand",
                "description": "1% Metallschicht",
                "category_path": ["Electronics", "Resistors"],
                "unit": "pcs",
                "min_quantity": 50,
                "initial_quantity": 0,
                "attributes": {
                    "value": "10kΩ",
                    "package": "0805",
                    "footprint": "",
                },
            },
        )
    ).json()
    item_id = created["id"]

    # 1. Full detail view keeps left specs card permanently visible and swaps right column between Stock/Audit and Edit Card
    detail = await client.get(f"/items/{item_id}")
    assert detail.status_code == 200
    dhtml = detail.text
    assert f"openItemDrawer({item_id})" not in dhtml
    assert 'id="detail-edit-toggle-btn"' in dhtml
    assert 'id="detail-edit-cancel-top-btn"' in dhtml
    assert 'id="detail-edit-save-top-btn"' in dhtml

    specs_aside = dhtml.split('id="item-detail-specs-card"', 1)[1].split("</aside>", 1)[0]
    assert 'x-show="!isEditing"' not in specs_aside
    assert 'id="item-detail-edit-form"' not in specs_aside
    assert 'class="qr-box"' in specs_aside

    right_col = dhtml.split('id="item-detail-right-col"', 1)[1].split("</section>", 1)[0]
    assert 'id="item-detail-edit-card"' in right_col
    assert "Bauteil bearbeiten" in right_col
    assert 'id="item-detail-edit-form"' in right_col
    assert f'id="detail-edit-name-{item_id}"' in right_col
    assert f'id="detail-edit-desc-{item_id}"' in right_col
    assert 'x-data="itemFootprintAutocomplete()"' in right_col
    assert 'class="footprint-light-box"' in right_col
    assert 'id="item-detail-stock-audit-pane"' in right_col
    assert 'x-show="!isEditing"' in right_col
    assert "Speichern" in dhtml
    assert "Abbrechen" in dhtml

    # 2. Submit full-page inline edit form (updates Title, Description, Specs, Footprint)
    upd = await client.post(
        f"/items/{item_id}/update",
        data={
            "name": "10kΩ 0805 Präzisionswiderstand",
            "description": "0.1% Dünnschicht SMD",
            "category_path_str": "Electronics > Resistors",
            "unit": "pcs",
            "min_quantity": "100",
            "attr_value": "10kΩ",
            "attr_package": "0805",
            "attr_footprint": chosen_fp_id,
            "attr_mpn": "ERA-6AEB103V",
            "attr_manufacturer": "Panasonic",
            "attr_voltage": "150V",
        },
        follow_redirects=False,
    )
    assert upd.status_code == 303
    assert upd.headers["location"] == f"/items/{item_id}?saved=1"

    saved_page = await client.get(upd.headers["location"])
    assert saved_page.status_code == 200
    assert "Bauteil-Stammdaten erfolgreich gespeichert." in saved_page.text
    assert "10kΩ 0805 Präzisionswiderstand" in saved_page.text
    assert "0.1% Dünnschicht SMD" in saved_page.text
    assert chosen_fp_id in saved_page.text
    assert "Panasonic" in saved_page.text

    # 3. Quick-View Drawer is read-only (no duplicate inline edit form), links Edit Item -> /items/{id}?edit=1,
    #    and hides 'Vollansicht öffnen ↗' when already on /items/{id}
    drawer_from_inv = await client.get(
        f"/items/{item_id}/drawer",
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/inventory"},
    )
    assert drawer_from_inv.status_code == 200
    assert f'action="/items/{item_id}/update"' not in drawer_from_inv.text
    assert 'x-data="itemFootprintAutocomplete()"' not in drawer_from_inv.text
    assert "editingItem" not in drawer_from_inv.text
    assert "drawerEditing" not in drawer_from_inv.text
    assert f'href="/items/{item_id}?edit=1"' in drawer_from_inv.text
    assert "Vollansicht öffnen ↗" in drawer_from_inv.text

    drawer_from_self = await client.get(
        f"/items/{item_id}/drawer",
        headers={"HX-Request": "true", "HX-Current-URL": f"http://testserver/items/{item_id}"},
    )
    assert drawer_from_self.status_code == 200
    assert "Vollansicht öffnen ↗" not in drawer_from_self.text

    # 4. GET /items/{id}?edit=1 opens directly in active edit mode (isEditing=true) with left specs/QR visible
    edit_detail = await client.get(f"/items/{item_id}?edit=1")
    assert edit_detail.status_code == 200
    ehtml = edit_detail.text
    assert "isEditing: true" in ehtml
    assert "window.history.replaceState" in ehtml
    assert "this.stripUrlParams(['edit', 'saved'])" in ehtml

    edit_card_open = ehtml.split('id="item-detail-edit-card"', 1)[1].split(">", 1)[0]
    assert "x-cloak" not in edit_card_open
    stock_pane_open = ehtml.split('id="item-detail-stock-audit-pane"', 1)[1].split(">", 1)[0]
    assert "x-cloak" in stock_pane_open
    specs_aside_edit = ehtml.split('id="item-detail-specs-card"', 1)[1].split("</aside>", 1)[0]
    assert 'class="qr-box"' in specs_aside_edit


async def test_clickable_category_breadcrumbs_and_recursive_inventory_filter(
    client: AsyncClient,
) -> None:
    mcu_item = (
        await client.post(
            "/api/items",
            json={
                "name": "ESP32-S3-WROOM-1",
                "description": "Dual-core Wi-Fi & BLE MCU",
                "category_path": ["Electronics", "Integrated Circuits", "Microcontrollers"],
                "unit": "pcs",
                "min_quantity": 2,
                "initial_quantity": 5,
                "attributes": {"mpn": "ESP32-S3-WROOM-1", "package": "Module"},
            },
        )
    ).json()
    resistor_item = (
        await client.post(
            "/api/items",
            json={
                "name": "4.7k Through-Hole Resistor",
                "description": "1/4W Metal Film",
                "category_path": ["Electronics", "Passive Components", "Resistors"],
                "unit": "pcs",
                "min_quantity": 10,
                "initial_quantity": 50,
                "attributes": {"value": "4.7kΩ", "package": "Axial"},
            },
        )
    ).json()
    filament_item = (
        await client.post(
            "/api/items",
            json={
                "name": "Prusament PETG Jet Black",
                "description": "1.75mm 1kg Spool",
                "plugin_type": "filament",
                "category_path": ["Filaments", "PETG"],
                "unit": "spool",
                "min_quantity": 1,
                "initial_quantity": 2,
                "attributes": {},
            },
        )
    ).json()

    cats_res = await client.get("/api/admin/categories")
    assert cats_res.status_code == 200
    cats = cats_res.json()
    by_path = {c["path"]: c["id"] for c in cats}
    elec_id = by_path["Electronics"]
    ic_id = by_path["Electronics › Integrated Circuits"]
    mcu_id = by_path["Electronics › Integrated Circuits › Microcontrollers"]
    filaments_root_id = by_path["Filaments"]

    mcu_item_id = mcu_item["id"]
    mcu_code = mcu_item["code"]

    # 1. Full Item Detail View (/items/{id}) renders all hierarchy segments as clickable filter links + static monospace item badge
    detail_res = await client.get(f"/items/{mcu_item_id}")
    assert detail_res.status_code == 200
    dhtml = detail_res.text
    header_crumb = dhtml.split('class="item-header-crumb-row mono"', 1)[1].split("</div>", 1)[0]

    for cid, cname in [
        (elec_id, "Elektronik"),
        (ic_id, "Integrierte Schaltkreise"),
        (mcu_id, "Microcontrollers"),
    ]:
        assert f'href="/inventory?category_id={cid}"' in header_crumb
        assert "text-sky-400 hover:text-sky-300 hover:underline transition-colors" in header_crumb
        assert f'title="Bestand nach Kategorie filtern: {cname}"' in header_crumb
        assert f">{cname}</a>" in header_crumb

    assert '<span class="cat-crumb-sep" aria-hidden="true">›</span>' in header_crumb
    assert f'<span class="badge mono item-code-badge">{mcu_code}</span>' in header_crumb
    assert f">{mcu_code}</a>" not in header_crumb

    # 2. Component Detail Drawer (/items/{id}/drawer) renders identical clickable hierarchy links + static item badge
    drawer_res = await client.get(
        f"/items/{mcu_item_id}/drawer",
        headers={"HX-Request": "true", "HX-Current-URL": "http://testserver/inventory"},
    )
    assert drawer_res.status_code == 200
    dr_html = drawer_res.text
    drawer_crumb = dr_html.split('class="drawer-hero-crumb"', 1)[1].split("</div>", 1)[0]

    for cid, cname in [
        (elec_id, "Elektronik"),
        (ic_id, "Integrierte Schaltkreise"),
        (mcu_id, "Microcontrollers"),
    ]:
        assert f'href="/inventory?category_id={cid}"' in drawer_crumb
        assert f'title="Bestand nach Kategorie filtern: {cname}"' in drawer_crumb
        assert f">{cname}</a>" in drawer_crumb

    assert '<span class="cat-crumb-sep" aria-hidden="true">›</span>' in drawer_crumb
    assert f">{mcu_code}</span>" in dr_html
    assert f">{mcu_code}</a>" not in dr_html

    # 3. Recursive /inventory?category_id=... filtering:
    # Leaf category filters to Microcontrollers only
    inv_leaf = await client.get(f"/inventory?category_id={mcu_id}")
    assert inv_leaf.status_code == 200
    assert "ESP32-S3-WROOM-1" in inv_leaf.text
    assert "4.7k Through-Hole Resistor" not in inv_leaf.text
    assert "Prusament PETG Jet Black" not in inv_leaf.text

    # Intermediate parent category includes child Microcontrollers, excludes Resistors
    inv_mid = await client.get(f"/inventory?category_id={ic_id}")
    assert inv_mid.status_code == 200
    assert "ESP32-S3-WROOM-1" in inv_mid.text
    assert "4.7k Through-Hole Resistor" not in inv_mid.text

    # Root category (Electronics) recursively includes both Microcontrollers and Resistors
    inv_root = await client.get(f"/inventory?category_id={elec_id}")
    assert inv_root.status_code == 200
    assert mcu_item["name"] in inv_root.text
    assert resistor_item["name"] in inv_root.text
    assert filament_item["name"] not in inv_root.text

    # Non-default domain root category (Filaments) automatically switches domain tab and includes PETG child items
    inv_fil = await client.get(f"/inventory?category_id={filaments_root_id}")
    assert inv_fil.status_code == 200
    assert filament_item["name"] in inv_fil.text
    assert mcu_item["name"] not in inv_fil.text
