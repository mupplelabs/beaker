from __future__ import annotations

import html as html_lib
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, ItemStock, StorageLocation
from app.services import AiJobService, AuthService, CategoryResolverService, InventoryService, WikiIndexService


@pytest.fixture()
async def tree_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    data_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "beaker_tree_filters.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        await session.commit()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, session_factory

    await dispose_engine()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_recursive_location_id_subtree_filtering(tree_env) -> None:
    client, session_factory = tree_env
    async with session_factory() as session:
        dadcave = StorageLocation(name="Dadcave", code="BKR:LOC:100")
        garage = StorageLocation(name="Garage", code="BKR:LOC:101")
        session.add_all([dadcave, garage])
        await session.flush()

        wandschrank = StorageLocation(name="Wandschrank", code="BKR:LOC:102", parent_id=dadcave.id)
        ams = StorageLocation(name="Bambu AMS", code="BKR:LOC:103", parent_id=dadcave.id)
        session.add_all([wandschrank, ams])
        await session.flush()

        bin_r1 = StorageLocation(name="Bin R1-C1", code="BKR:LOC:104", parent_id=wandschrank.id)
        ams_slot_1 = StorageLocation(name="AMS Slot 1", code="BKR:LOC:105", parent_id=ams.id)
        session.add_all([bin_r1, ams_slot_1])
        await session.flush()

        tray_a = StorageLocation(name="Tray A", code="BKR:LOC:106", parent_id=bin_r1.id)
        session.add(tray_a)
        await session.flush()

        cat_el = (
            await session.execute(select(Category).where(Category.slug == "resistors"))
        ).scalar_one_or_none()
        cat_fil = (
            await session.execute(select(Category).where(Category.plugin_type == "filament"))
        ).scalars().first()

        item_direct = Item(
            name="Direct Dadcave Board",
            plugin_type="electronics",
            category_id=cat_el.id if cat_el else None,
        )
        item_deep = Item(
            name="Deep Tray Resistor 10k",
            plugin_type="electronics",
            category_id=cat_el.id if cat_el else None,
        )
        item_garage = Item(
            name="Garage Multimeter",
            plugin_type="electronics",
            category_id=cat_el.id if cat_el else None,
        )
        item_spool = Item(
            name="Bambu PLA Basic Red",
            plugin_type="filament",
            category_id=cat_fil.id if cat_fil else None,
            attributes={"material": "PLA", "color_name": "Red", "ams_slot": 1},
        )
        session.add_all([item_direct, item_deep, item_garage, item_spool])
        await session.flush()

        session.add_all(
            [
                ItemStock(item_id=item_direct.id, storage_location_id=dadcave.id, quantity=2),
                ItemStock(item_id=item_deep.id, storage_location_id=tray_a.id, quantity=50),
                ItemStock(item_id=item_garage.id, storage_location_id=garage.id, quantity=1),
                ItemStock(item_id=item_spool.id, storage_location_id=ams_slot_1.id, quantity=1),
            ]
        )
        await session.commit()

        dadcave_id = dadcave.id
        wandschrank_id = wandschrank.id
        ams_id = ams.id

    # Filtering by parent Wandschrank finds grandchild item in Tray A
    r_wand = await client.get(f"/inventory?domain=electronics&location_id={wandschrank_id}")
    assert r_wand.status_code == 200
    assert "Deep Tray Resistor 10k" in r_wand.text
    assert "Direct Dadcave Board" not in r_wand.text
    assert "Garage Multimeter" not in r_wand.text

    # Filtering by root Dadcave finds both direct and deep descendant items, not Garage
    r_dad = await client.get(f"/inventory?domain=electronics&location_id={dadcave_id}")
    assert r_dad.status_code == 200
    assert "Direct Dadcave Board" in r_dad.text
    assert "Deep Tray Resistor 10k" in r_dad.text
    assert "Garage Multimeter" not in r_dad.text

    # Filtering filament by Bambu AMS finds spool in AMS Slot 1
    r_ams = await client.get(f"/inventory?domain=filament&location_id={ams_id}")
    assert r_ams.status_code == 200
    assert "Bambu PLA Basic Red" in r_ams.text

    # JSON API /api/items also resolves descendants
    r_api = await client.get(f"/api/items?location_id={wandschrank_id}")
    assert r_api.status_code == 200
    names = [row["name"] for row in r_api.json()]
    assert names == ["Deep Tray Resistor 10k"]


@pytest.mark.asyncio
async def test_active_filter_chips_render_and_single_click_removal(tree_env) -> None:
    client, session_factory = tree_env
    async with session_factory() as session:
        loc_root = StorageLocation(name="Dadcave", code="BKR:LOC:200")
        session.add(loc_root)
        await session.flush()
        loc_child = StorageLocation(name="Bambu AMS", code="BKR:LOC:201", parent_id=loc_root.id)
        session.add(loc_child)
        await session.flush()
        cat_fil = (
            await session.execute(select(Category).where(Category.plugin_type == "filament"))
        ).scalars().first()
        await session.commit()
        loc_child_id = loc_child.id
        cat_fil_id = cat_fil.id if cat_fil else None

    # No filters -> bar is hidden / no active-filter-chip
    r_clean = await client.get("/inventory?domain=filament")
    assert r_clean.status_code == 200
    assert 'data-testid="active-filter-chip-' not in r_clean.text

    # Multiple active filters
    url = (
        f"/inventory?domain=filament&q=petg&location_id={loc_child_id}"
        f"&class=pla&low_only=1&color_group=red"
        + (f"&category_id={cat_fil_id}" if cat_fil_id else "")
    )
    r_multi = await client.get(url)
    assert r_multi.status_code == 200
    html = r_multi.text
    assert 'data-testid="inventory-active-filters"' in html
    assert "Dadcave › Bambu AMS" in html
    assert "&quot;petg&quot;" in html or '"petg"' in html
    assert 'data-testid="active-filter-clear-all"' in html
    assert 'href="/inventory?domain=filament"' in html

    # Extract remove_url for search chip (`q`) and verify it only removes `q`
    m = re.search(
        r'href="([^"]+)"[^>]*data-testid="active-filter-chip-q"',
        html,
    )
    assert m is not None
    remove_q_url = html_lib.unescape(m.group(1))
    parsed = urlparse(remove_q_url)
    qs = parse_qs(parsed.query)
    assert qs.get("domain") == ["filament"]
    assert "q" not in qs
    assert qs.get("location_id") == [str(loc_child_id)]
    assert qs.get("class") == ["pla"]
    assert qs.get("low_only") == ["1"]
    assert qs.get("color_group") == ["red"]

    # HTMX partial swap includes OOB active filter bar update
    r_htmx = await client.get(
        f"/inventory?domain=filament&q=petg&location_id={loc_child_id}",
        headers={"HX-Request": "true", "HX-Target": "inventory-table-stage"},
    )
    assert r_htmx.status_code == 200
    assert 'id="inventory-active-filters"' in r_htmx.text
    assert 'hx-swap-oob="outerHTML"' in r_htmx.text


@pytest.mark.asyncio
async def test_location_dropdown_preserves_preorder_parent_before_children(tree_env) -> None:
    client, session_factory = tree_env
    async with session_factory() as session:
        dadcave = StorageLocation(name="Dadcave", code="BKR:LOC:300")
        session.add(dadcave)
        await session.flush()

        wandschrank = StorageLocation(name="Wandschrank", code="BKR:LOC:301", parent_id=dadcave.id)
        ams = StorageLocation(name="Bambu AMS", code="BKR:LOC:302", parent_id=dadcave.id)
        session.add_all([wandschrank, ams])
        await session.flush()

        # Deliberately names that sort alphabetically BEFORE "Wandschrank"
        bin_1 = StorageLocation(name="Bin R1-C1", code="BKR:LOC:303", parent_id=wandschrank.id)
        bin_2 = StorageLocation(name="Bin R1-C2", code="BKR:LOC:304", parent_id=wandschrank.id)
        bin_10 = StorageLocation(name="Bin R1-C10", code="BKR:LOC:305", parent_id=wandschrank.id)
        slot_1 = StorageLocation(name="AMS Slot 1", code="BKR:LOC:306", parent_id=ams.id)
        session.add_all([bin_1, bin_2, bin_10, slot_1])
        await session.commit()

        ordered_names = [loc.name for loc in await InventoryService.list_locations(session)]
        assert ordered_names == [
            "Dadcave",
            "Bambu AMS",
            "AMS Slot 1",
            "Wandschrank",
            "Bin R1-C1",
            "Bin R1-C2",
            "Bin R1-C10",
        ]

    r = await client.get("/inventory?domain=electronics")
    assert r.status_code == 200
    # Extract options JSON from inv-filter-location-combobox
    m = re.search(
        r'data-testid="inv-filter-location-combobox"[\s\S]*?options:\s*(\[[^\n]*?\])\s*\n',
        r.text,
    )
    assert m is not None
    opts = json.loads(html_lib.unescape(m.group(1)))
    wandschrank_matches = [o["label"] for o in opts if "wandschrank" in o["label"].lower()]
    assert wandschrank_matches == [
        "Dadcave › Wandschrank (BKR:LOC:301)",
        "Dadcave › Wandschrank › Bin R1-C1 (BKR:LOC:303)",
        "Dadcave › Wandschrank › Bin R1-C2 (BKR:LOC:304)",
        "Dadcave › Wandschrank › Bin R1-C10 (BKR:LOC:305)",
    ]


@pytest.mark.asyncio
async def test_quick_filter_pills_preserve_existing_query_params_and_oob_swap(tree_env) -> None:
    client, _session_factory = tree_env

    # (a) Initial GET with location_id, q, low_only, and extra param match_hex
    r = await client.get(
        "/inventory?domain=literature&location_id=14&low_only=1&q=dune&match_hex=ff0000"
    )
    assert r.status_code == 200
    html = r.text

    pills_block_m = re.search(
        r'data-testid="inventory-quick-pills"[\s\S]*?</div>',
        html,
    )
    assert pills_block_m is not None
    pills_block = pills_block_m.group(0)

    # Clicking Fiction should preserve location_id, low_only, q, match_hex and set class=fiction
    fiction_m = re.search(
        r'href="([^"]*class=fiction[^"]*)"',
        pills_block,
    )
    assert fiction_m is not None
    fiction_url = html_lib.unescape(fiction_m.group(1))
    qs = parse_qs(urlparse(fiction_url).query)
    assert qs.get("domain") == ["literature"]
    assert qs.get("class") == ["fiction"]
    assert qs.get("location_id") == ["14"]
    assert qs.get("low_only") == ["1"]
    assert qs.get("q") == ["dune"]
    assert qs.get("match_hex") == ["ff0000"]

    # Clicking "All Literature" (first pill) removes class while preserving all other params
    first_pill_m = re.search(r'<a\s+href="([^"]+)"', pills_block)
    assert first_pill_m is not None
    all_url = html_lib.unescape(first_pill_m.group(1))
    all_qs = parse_qs(urlparse(all_url).query)
    assert all_qs.get("domain") == ["literature"]
    assert "class" not in all_qs
    assert all_qs.get("location_id") == ["14"]
    assert all_qs.get("low_only") == ["1"]
    assert all_qs.get("q") == ["dune"]
    assert all_qs.get("match_hex") == ["ff0000"]

    # HTMX partial swap also OOB-updates #inventory-class-pills with preserved params
    r_htmx = await client.get(
        "/inventory?domain=literature&location_id=14&low_only=1&q=dune",
        headers={"HX-Request": "true", "HX-Target": "inventory-table-stage"},
    )
    assert r_htmx.status_code == 200
    assert 'id="inventory-class-pills"' in r_htmx.text
    assert 'hx-swap-oob="outerHTML"' in r_htmx.text
    assert "location_id=14" in r_htmx.text


@pytest.mark.asyncio
async def test_filament_subtabs_render_before_pills_and_search_and_chips_inside_search_card(
    tree_env,
) -> None:
    client, _session_factory = tree_env

    r = await client.get("/inventory?domain=filament&low_only=1")
    assert r.status_code == 200
    html = r.text

    # (b) Filaments sub-tabs render before quick pills and search input
    idx_subtabs = html.index('data-testid="filament-subtabs"')
    idx_pills = html.index('data-testid="inventory-quick-pills"')
    idx_search_panel = html.index('class="panel inventory-search-panel"')
    idx_search_input = html.index('id="inv-search-q"')
    assert idx_subtabs < idx_pills < idx_search_panel < idx_search_input

    # (c) Active filter chips are rendered inside the inventory-search-panel container
    panel_end = html.index("</section>", idx_search_panel)
    idx_active_filters = html.index('data-testid="inventory-active-filters"')
    assert idx_search_panel < idx_active_filters < panel_end
