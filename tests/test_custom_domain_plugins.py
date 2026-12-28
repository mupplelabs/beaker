from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, StorageLocation
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    LLMService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


def _create_vinyl_plugin(custom_plugins_dir: Path) -> Path:
    plugin_dir = custom_plugins_dir / "vinyl"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)

    (plugin_dir / "manifest.yaml").write_text(
        """name: vinyl
version: "0.1.0"
display_name: Vinyl Records
display_name_key: plugins.vinyl.display_name
description: Vinyl record collection
icon: disc
default_unit: pcs
prompt_file: prompt.txt
categories_file: categories.yaml
views:
  enabled: [list, grid, shelf]
  default: grid
  card:
    subtitle: artist
    badges: [format, year]
actions:
  item_row: [stock_adjust, detail, qr]
attributes:
  - key: artist
    type: string
    label_key: plugins.vinyl.attributes.artist
    example: "Miles Davis"
    show_in_table: true
    required: true
  - key: format
    type: enum
    label_key: plugins.vinyl.attributes.format
    options: ["LP", "EP", "7-inch", "12-inch"]
    show_in_table: true
  - key: year
    type: number
    label_key: plugins.vinyl.attributes.year
    example: "1959"
    unit: ""
    placeholder: "1959"
    show_in_table: true
  - key: rpm
    type: number
    label_key: plugins.vinyl.attributes.rpm
    unit: "RPM"
    placeholder: "33"
""",
        encoding="utf-8",
    )

    (plugin_dir / "categories.yaml").write_text(
        """plugin_type: vinyl
categories:
  - slug: vinyl
    name_en: Vinyl Records
    name_de: Schallplatten
  - slug: vinyl.jazz
    parent_slug: vinyl
    name_en: Jazz
    name_de: Jazz
""",
        encoding="utf-8",
    )

    (plugin_dir / "prompt.txt").write_text(
        "Extract vinyl record metadata in {language_label}.\nExisting categories:\n{existing_categories}",
        encoding="utf-8",
    )

    (plugin_dir / "locales" / "de.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "vinyl": {
                        "display_name": "Schallplatten",
                        "attributes": {
                            "artist": "Künstler",
                            "format": "Format",
                            "year": "Jahr",
                            "rpm": "Drehzahl",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "vinyl": {
                        "display_name": "Vinyl Records",
                        "attributes": {
                            "artist": "Artist",
                            "format": "Format",
                            "year": "Year",
                            "rpm": "Speed",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.fixture()
async def custom_plugin_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_vinyl_plugin(custom_plugins_dir)

    db_path = data_dir / "beaker_custom_plugins.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    get_plugin_loader_service().reload_plugins()
    get_i18n_service().reload()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(
            session, custom_plugins_dir=custom_plugins_dir
        )

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()


async def test_custom_plugin_discovery_and_category_seeding(
    custom_plugin_client: AsyncClient,
) -> None:
    loader = get_plugin_loader_service()
    vinyl = loader.get_plugin("vinyl")
    assert vinyl is not None
    assert vinyl.is_custom is True
    assert vinyl.views.enabled == ("list", "grid", "shelf")
    assert vinyl.views.default == "grid"
    assert vinyl.views.card.subtitle == "artist"
    assert vinyl.views.card.badges == ("format", "year")
    assert vinyl.actions.item_row == ("stock_adjust", "detail", "qr")

    attr_map = {a.key: a for a in vinyl.attributes}
    assert attr_map["format"].attr_type == "enum"
    assert attr_map["format"].options == ("LP", "EP", "7-inch", "12-inch")
    assert attr_map["rpm"].unit == "RPM"
    assert attr_map["year"].placeholder == "1959"

    session_factory = get_session_factory()
    async with session_factory() as session:
        cats = (
            await session.execute(
                select(Category).where(Category.plugin_type == "vinyl")
            )
        ).scalars().all()
        slugs = {c.slug for c in cats}
        assert "vinyl" in slugs
        assert "vinyl.jazz" in slugs


async def test_custom_plugin_inventory_views_and_item_lifecycle(
    custom_plugin_client: AsyncClient,
) -> None:
    # Empty inventory view renders custom domain without Phase-3 placeholder
    resp_empty = await custom_plugin_client.get("/inventory?domain=vinyl")
    assert resp_empty.status_code == 200
    assert "Schallplatten" in resp_empty.text

    # Create storage location & vinyl item via POST /items/create
    session_factory = get_session_factory()
    async with session_factory() as session:
        loc = StorageLocation(name="Kallax A1", code="KLX-A1")
        session.add(loc)
        await session.commit()
        await session.refresh(loc)
        loc_id = loc.id

    create_resp = await custom_plugin_client.post(
        "/items/create",
        data={
            "name": "Kind of Blue",
            "plugin_type": "vinyl",
            "description": "1959 Columbia pressing",
            "category_slug": "vinyl.jazz",
            "unit": "pcs",
            "initial_quantity": "1",
            "storage_location_id": str(loc_id),
            "attr_artist": "Miles Davis",
            "attr_format": "LP",
            "attr_year": "1959",
            "attr_rpm": "33",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code in (302, 303)

    async with session_factory() as session:
        item = (
            await session.execute(select(Item).where(Item.plugin_type == "vinyl"))
        ).scalars().first()
        assert item is not None
        assert item.name == "Kind of Blue"
        assert item.attributes["artist"] == "Miles Davis"
        assert item.attributes["format"] == "LP"
        assert item.attributes["year"] == "1959"
        item_id = item.id

    # Inventory view renders list, generic grid, and generic shelf + view switcher
    inv_resp = await custom_plugin_client.get("/inventory?domain=vinyl")
    assert inv_resp.status_code == 200
    assert 'data-testid="domain-view-switch"' in inv_resp.text
    assert 'data-testid="inventory-generic-grid"' in inv_resp.text
    assert 'data-testid="inventory-generic-shelf"' in inv_resp.text
    assert "Miles Davis" in inv_resp.text
    assert "Kind of Blue" in inv_resp.text
    assert "Kallax A1" in inv_resp.text

    # Item detail page & generic edit form
    detail_resp = await custom_plugin_client.get(f"/items/{item_id}")
    assert detail_resp.status_code == 200
    assert "Miles Davis" in detail_resp.text
    assert "1959" in detail_resp.text
    assert 'name="attr_artist"' in detail_resp.text
    assert 'name="attr_format"' in detail_resp.text

    # Item detail drawer
    drawer_resp = await custom_plugin_client.get(f"/items/{item_id}/drawer")
    assert drawer_resp.status_code == 200
    assert "Miles Davis" in drawer_resp.text
    assert "LP" in drawer_resp.text

    # Update via POST /items/{id}/update
    upd_resp = await custom_plugin_client.post(
        f"/items/{item_id}/update",
        data={
            "name": "Kind of Blue (Mono)",
            "description": "Original Mono",
            "attr_artist": "Miles Davis",
            "attr_format": "LP",
            "attr_year": "1959",
            "attr_rpm": "33",
        },
        follow_redirects=False,
    )
    assert upd_resp.status_code in (302, 303)

    async with session_factory() as session:
        updated = await session.get(Item, item_id)
        assert updated is not None
        assert updated.name == "Kind of Blue (Mono)"


async def test_custom_plugin_generic_llm_schema_and_parsing(
    custom_plugin_client: AsyncClient,
) -> None:
    openai_schema = LLMService.build_capture_schema("vinyl", provider="openai", is_crop=False)
    item_props = openai_schema["properties"]["components"]["items"]["properties"]
    assert "artist" in item_props
    assert item_props["format"]["enum"] == ["LP", "EP", "7-inch", "12-inch", None]
    assert "number" in item_props["year"]["type"]

    gemini_schema = LLMService.build_capture_schema("vinyl", provider="gemini", is_crop=True)
    assert gemini_schema["type"] == "OBJECT"
    assert "artist" in gemini_schema["properties"]
    assert gemini_schema["properties"]["format"]["enum"] == ["LP", "EP", "7-inch", "12-inch"]

    # Heuristic fallback preserves custom plugin_type
    fb = LLMService._heuristic_fallback("Miles Davis Kind of Blue LP", "de", plugin_type="vinyl")
    assert fb["components"][0]["plugin_type"] == "vinyl"

    # _group_and_postprocess_components extracts custom attributes into LLMCaptureResult
    items_out, _boxes_out = LLMService._group_and_postprocess_components(
        {
            "components": [
                {
                    "suggested_name": "Blue Train",
                    "description": "Blue Note 1577",
                    "category_path": ["Vinyl Records", "Jazz"],
                    "artist": "John Coltrane",
                    "format": "LP",
                    "year": 1957,
                    "rpm": 33,
                    "quantity": 1,
                    "confidence": 0.92,
                }
            ]
        },
        prompt_text="",
        target_language="en",
        existing_paths=[["Vinyl Records", "Jazz"]],
        plugin_type="vinyl",
    )
    assert items_out[0].plugin_type == "vinyl"
    assert items_out[0].attributes["artist"] == "John Coltrane"
    assert items_out[0].attributes["format"] == "LP"
    assert items_out[0].attributes["year"] == 1957

    # Full infer_capture flow (with unreachable LLM -> offline heuristic fallback)
    session_factory = get_session_factory()
    async with session_factory() as session:
        outcome = await LLMService.capture_multimodal(
            session,
            prompt_text="Miles Davis Kind of Blue",
            target_language="de",
            plugin_type="vinyl",
            record_usage=False,
        )
    assert outcome.items
    assert outcome.items[0].plugin_type == "vinyl"


async def test_deleted_or_unknown_plugin_item_renders_gracefully(
    custom_plugin_client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        orphan_item = await InventoryService.create_item(
            session,
            name="Orphaned Item",
            user_id=1,
            plugin_type="removed_plugin",
            attributes={"custom_key": "custom_val"},
            initial_quantity=1,
        )
        orphan_id = orphan_item.id

    detail_resp = await custom_plugin_client.get(f"/items/{orphan_id}")
    assert detail_resp.status_code == 200
    assert "Orphaned Item" in detail_resp.text
    assert "custom_val" in detail_resp.text

    drawer_resp = await custom_plugin_client.get(f"/items/{orphan_id}/drawer")
    assert drawer_resp.status_code == 200
    assert "Orphaned Item" in drawer_resp.text
    assert "custom_val" in drawer_resp.text


async def test_capture_modes_and_central_barcode_scanner(
    custom_plugin_client: AsyncClient,
) -> None:
    # Default vinyl plugin has photo/text/manual, no barcode
    loader = get_plugin_loader_service()
    vinyl = loader.get_plugin("vinyl")
    assert vinyl is not None
    assert vinyl.capture.modes == ("photo", "text", "manual")
    assert vinyl.capture.default == "photo"
    assert vinyl.capture.barcode_target is None

    r_vinyl = await custom_plugin_client.get("/items/capture?domain=vinyl")
    assert r_vinyl.status_code == 200
    assert 'data-domain-section="vision-tabs"' in r_vinyl.text
    assert 'data-initial-mode="photo"' in r_vinyl.text
    assert 'id="capture-tab-barcode"' in r_vinyl.text

    # Add a second custom plugin with opt-in barcode mode + barcode_target
    tools_dir = loader.custom_plugins_dir / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    (tools_dir / "manifest.yaml").write_text(
        """name: tools
version: "0.1.0"
display_name: Workshop Tools
icon: wrench
default_unit: pcs
capture:
  modes: [barcode, manual, invalid_mode, barcode]
  default: barcode
  barcode_target: serial_number
attributes:
  - key: serial_number
    type: string
    show_in_table: true
  - key: brand
    type: string
""",
        encoding="utf-8",
    )
    loader.reload_plugins()
    tools_pl = loader.get_plugin("tools")
    assert tools_pl is not None
    assert tools_pl.capture.modes == ("barcode", "manual")
    assert tools_pl.capture.default == "barcode"
    assert tools_pl.capture.barcode_target == "serial_number"

    r_tools = await custom_plugin_client.get("/items/capture?domain=tools")
    assert r_tools.status_code == 200
    html = r_tools.text
    assert 'data-capture-domain="tools"' in html
    assert 'data-initial-mode="barcode"' in html
    assert 'data-testid="capture-barcode-section"' in html
    assert 'id="capture-barcode-input"' in html
    assert 'id="capture-barcode-camera-btn"' in html
    assert 'openBarcodeScanner()' in html
    assert 'id="capture-barcode-reader"' not in html
    assert 'id="capture-barcode-apply-btn"' in html
    assert 'name="attr_serial_number"' in html
    assert "serial_number" in html


async def test_declarative_quick_filters_in_manifest(
    custom_plugin_client: AsyncClient,
) -> None:
    loader = get_plugin_loader_service()

    # Custom plugin without quick_filters hides the pills bar and avoids raw i18n keys
    r_no_qf = await custom_plugin_client.get("/inventory?domain=vinyl")
    assert r_no_qf.status_code == 200
    assert "inventory_filters.pills_label_vinyl" not in r_no_qf.text
    assert 'data-testid="inventory-quick-pills"' in r_no_qf.text

    # Custom plugin with declarative quick_filters (attribute, category_slug, lending_status, dynamic_attribute)
    bg_dir = loader.custom_plugins_dir / "boardgames"
    bg_dir.mkdir(parents=True, exist_ok=True)
    (bg_dir / "manifest.yaml").write_text(
        """name: boardgames
version: "0.1.0"
display_name: Boardgames
icon: layers
default_unit: pcs
attributes:
  - key: publisher
    type: string
    show_in_table: true
  - key: mechanic
    type: string
    show_in_table: true
quick_filters:
  all_label: All Games
  label: Boardgame Filters
  dynamic_attribute: publisher
  pills:
    - key: coop
      label: Co-op
      match:
        attribute: mechanic
        value: coop
    - key: strategy
      label: Strategy
      match:
        category_slug: boardgames.strategy
    - key: lent_out
      label: Lent Out
      match:
        lending_status: lent_out
""",
        encoding="utf-8",
    )
    (bg_dir / "categories.yaml").write_text(
        """plugin_type: boardgames
categories:
  - slug: boardgames.strategy
    name_en: Strategy
    name_de: Strategie
  - slug: boardgames.family
    name_en: Family
    name_de: Familie
""",
        encoding="utf-8",
    )
    loader.reload_plugins()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await CategoryResolverService.seed_all_plugins(session)
        await session.commit()

        from sqlmodel import select

        strat_cat = (
            await session.execute(
                select(Category).where(Category.slug == "boardgames.strategy")
            )
        ).scalar_one()
        fam_cat = (
            await session.execute(
                select(Category).where(Category.slug == "boardgames.family")
            )
        ).scalar_one()

        await InventoryService.create_item(
            session,
            name="Spirit Island",
            user_id=1,
            plugin_type="boardgames",
            category_id=fam_cat.id,
            attributes={"publisher": "Pegasus", "mechanic": "Coop / Area Control"},
            initial_quantity=1,
        )
        lent_game = await InventoryService.create_item(
            session,
            name="Terra Mystica",
            user_id=1,
            plugin_type="boardgames",
            category_id=strat_cat.id,
            attributes={"publisher": "Feuerland", "mechanic": "Engine Building"},
            initial_quantity=1,
        )
        lent_game.lent_to_user_id = 1
        session.add(lent_game)
        await InventoryService.create_item(
            session,
            name="Codenames",
            user_id=1,
            plugin_type="boardgames",
            category_id=fam_cat.id,
            attributes={"publisher": "CGE", "mechanic": "Word"},
            initial_quantity=1,
        )
        await session.commit()

    r_all = await custom_plugin_client.get("/inventory?domain=boardgames")
    assert r_all.status_code == 200
    assert 'aria-label="Boardgame Filters"' in r_all.text
    for expected in ("All Games", "Co-op", "Strategy", "Lent Out", "Pegasus", "Feuerland", "CGE"):
        assert expected in r_all.text

    # Attribute token match
    r_coop = await custom_plugin_client.get("/inventory?domain=boardgames&class=coop")
    assert r_coop.status_code == 200
    assert "Spirit Island" in r_coop.text
    assert "Terra Mystica" not in r_coop.text
    assert "Codenames" not in r_coop.text

    # Category slug match
    r_strat = await custom_plugin_client.get("/inventory?domain=boardgames&class=strategy")
    assert r_strat.status_code == 200
    assert "Terra Mystica" in r_strat.text
    assert "Spirit Island" not in r_strat.text

    # Lending status match
    r_lent = await custom_plugin_client.get("/inventory?domain=boardgames&class=lent_out")
    assert r_lent.status_code == 200
    assert "Terra Mystica" in r_lent.text
    assert "Codenames" not in r_lent.text

    # Dynamic attribute pill match
    r_dyn = await custom_plugin_client.get("/inventory?domain=boardgames&class=cge")
    assert r_dyn.status_code == 200
    assert "Codenames" in r_dyn.text
    assert "Spirit Island" not in r_dyn.text

