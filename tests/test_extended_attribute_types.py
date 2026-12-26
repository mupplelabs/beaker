from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category
from app.services import (
    AuthService,
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from app.services.llm_service import _attr_to_gemini_prop, _attr_to_openai_prop
from app.services.plugin_service import PluginAttributeDef, PluginLoaderService


def _create_boardgames_plugin(custom_plugins_dir: Path) -> Path:
    plugin_dir = custom_plugins_dir / "boardgames"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "badges").mkdir(parents=True, exist_ok=True)

    (plugin_dir / "badges" / "coop.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        '<circle cx="8" cy="8" r="6" fill="currentColor"/></svg>',
        encoding="utf-8",
    )

    (plugin_dir / "manifest.yaml").write_text(
        """name: boardgames
version: "0.1.0"
display_name: Board Games
display_name_key: plugins.boardgames.display_name
description: Board game collection
icon: package
default_unit: pcs
views:
  enabled: [list, grid]
  default: list
  table:
    swatch_attr: box_color
    swatch_size: lg
    subline_attrs: [play_mode, release_date]
  card:
    subtitle: release_date
    cover_aspect: portrait
    badges: [box_color, rating, play_mode]
capabilities:
  pick_by_light: false
attributes:
  - key: box_color
    type: color
    label_key: plugins.boardgames.attributes.box_color
    show_in_table: true
  - key: rating
    type: rating
    max: 5
    label_key: plugins.boardgames.attributes.rating
    show_in_table: true
    table_column: true
    inline_edit: true
  - key: release_date
    type: date
    label_key: plugins.boardgames.attributes.release_date
    show_in_table: true
  - key: play_mode
    type: svg_badge
    options: ["coop", "competitive", "solo"]
    label_key: plugins.boardgames.attributes.play_mode
    show_in_table: true
    inline_edit: true
""",
        encoding="utf-8",
    )

    (plugin_dir / "categories.yaml").write_text(
        """plugin_type: boardgames
categories:
  - slug: boardgames
    name_en: Board Games
    name_de: Brettspiele
""",
        encoding="utf-8",
    )

    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "boardgames": {
                        "display_name": "Board Games",
                        "attributes": {
                            "box_color": "Box Color",
                            "rating": "Rating",
                            "release_date": "Release Date",
                            "play_mode": "Play Mode",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "de.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "boardgames": {
                        "display_name": "Brettspiele",
                        "attributes": {
                            "box_color": "Boxfarbe",
                            "rating": "Bewertung",
                            "release_date": "Erscheinungsdatum",
                            "play_mode": "Spielmodus",
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.fixture()
async def ext_attr_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_boardgames_plugin(custom_plugins_dir)

    db_path = data_dir / "beaker_ext_attrs.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("CUSTOM_PLUGINS_DIR", str(custom_plugins_dir))

    from app.config import get_settings

    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()

    await dispose_engine()
    await configure_engine(db_url)
    await init_db()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, custom_plugins_dir

    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()


def test_manifest_parsing_and_badge_resolution(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom_plugins"
    _create_boardgames_plugin(custom_dir)
    loader = PluginLoaderService(
        plugins_dir=tmp_path / "empty_builtin",
        custom_plugins_dir=custom_dir,
    )
    plugin = loader.get_plugin("boardgames")
    assert plugin is not None

    by_key = {a.key: a for a in plugin.attributes}
    assert by_key["box_color"].attr_type == "color"
    assert by_key["rating"].attr_type == "rating"
    assert by_key["rating"].max_rating == 5
    assert by_key["release_date"].attr_type == "date"
    assert by_key["play_mode"].attr_type == "svg_badge"
    assert by_key["play_mode"].options == ("coop", "competitive", "solo")

    assert loader.resolve_badge_file("boardgames", "coop") is not None
    assert loader.has_pick_by_light("boardgames") is False
    assert loader.has_table_actions("boardgames") is True

    # Plugin without stock_adjust, rating, lending, fill_level, or pick_by_light hides Actions column
    no_actions_dir = custom_dir / "stamps"
    no_actions_dir.mkdir(parents=True, exist_ok=True)
    (no_actions_dir / "manifest.yaml").write_text(
        "name: stamps\nversion: '0.1.0'\ndisplay_name: Stamps\nactions:\n  item_row: [detail, qr]\ncapabilities:\n  pick_by_light: false\n",
        encoding="utf-8",
    )
    loader.reload_plugins()
    assert loader.has_table_actions("stamps") is False
    assert loader.get_badge_url("boardgames", "coop") == "/api/plugins/boardgames/badges/coop"
    assert loader.resolve_badge_file("boardgames", "nonexistent") is None
    assert loader.resolve_badge_file("boardgames", "../manifest") is None
    assert loader.get_badge_url("boardgames", "../manifest") is None


def test_llm_schema_mapping_for_extended_types() -> None:
    color_attr = PluginAttributeDef(key="box_color", attr_type="color", example="#1e40af")
    rating_attr = PluginAttributeDef(key="rating", attr_type="rating", max_rating=5, example="4")
    date_attr = PluginAttributeDef(key="release_date", attr_type="date", example="2024-05-01")
    badge_attr = PluginAttributeDef(
        key="play_mode",
        attr_type="svg_badge",
        options=("coop", "solo"),
    )

    g_color = _attr_to_gemini_prop(color_attr)
    assert g_color["type"] == "STRING"
    assert "#RRGGBB" in g_color["description"]

    g_rating = _attr_to_gemini_prop(rating_attr)
    assert g_rating["type"] == "INTEGER"
    assert "1 to 5" in g_rating["description"]

    g_date = _attr_to_gemini_prop(date_attr)
    assert g_date["type"] == "STRING"
    assert "YYYY-MM-DD" in g_date["description"]

    g_badge = _attr_to_gemini_prop(badge_attr)
    assert g_badge["type"] == "STRING"
    assert g_badge["enum"] == ["coop", "solo"]

    o_rating = _attr_to_openai_prop(rating_attr)
    assert o_rating["type"] == ["integer", "null"]

    o_badge = _attr_to_openai_prop(badge_attr)
    assert o_badge["type"] == ["string", "null"]
    assert o_badge["enum"] == ["coop", "solo", None]


@pytest.mark.asyncio
async def test_extended_attribute_types_render_and_serve_badges(ext_attr_client) -> None:
    client, _ = ext_attr_client

    async with get_session_factory()() as session:
        await AuthService.bootstrap_defaults(session)
        cat = Category(plugin_type="boardgames", name="Board Games", slug="boardgames")
        session.add(cat)
        await session.flush()

        item = await InventoryService.create_item(
            session,
            name="Spirit Island",
            plugin_type="boardgames",
            category_id=cat.id,
            unit="pcs",
            attributes={
                "box_color": "#1e40af",
                "rating": 4,
                "release_date": "2017-06-01",
                "play_mode": "coop",
            },
            user_id=1,
        )
        await session.commit()
        item_id = item.id

    # Badge SVG endpoint
    badge_resp = await client.get("/api/plugins/boardgames/badges/coop")
    assert badge_resp.status_code == 200
    assert badge_resp.headers["content-type"].startswith("image/svg+xml")
    assert badge_resp.headers["x-content-type-options"] == "nosniff"
    assert "<svg" in badge_resp.text

    missing_badge = await client.get("/api/plugins/boardgames/badges/unknown")
    assert missing_badge.status_code == 404

    # Inventory list view
    inv_list = await client.get("/inventory?domain=boardgames&view=list")
    assert inv_list.status_code == 200
    html_list = inv_list.text
    assert 'data-attr-type="color"' in html_list
    assert "#1e40af" in html_list
    assert f'data-testid="table-swatch-{item_id}"' in html_list
    assert 'data-swatch-size="lg"' in html_list
    assert f'data-testid="table-subline-{item_id}"' in html_list
    assert "coop · 2017-06-01" in html_list
    assert 'data-inline-edit="rating"' in html_list
    assert 'class="th-plugin-extra" data-col-key="rating">Rating</th>' in html_list
    assert 'class="td-plugin-extra" data-col-key="rating"' in html_list
    assert "inline-rating-btn is-filled" in html_list
    assert 'data-inline-edit="svg_badge"' in html_list
    assert "/illuminate" not in html_list
    assert 'data-attr-type="date"' in html_list
    assert "2017-06-01" in html_list

    # Inline attribute update via HTMX returns updated table row
    upd_rating = await client.post(
        f"/items/{item_id}/attributes/rating",
        data={"value": "5", "view_mode": "inventory_row"},
        headers={"HX-Request": "true"},
    )
    assert upd_rating.status_code == 200
    assert f'id="inv-item-row-{item_id}"' in upd_rating.text
    assert upd_rating.text.count("inline-rating-btn is-filled") == 5
    assert "lightbulb" not in upd_rating.text

    # Invalid rating is rejected with 422
    bad_rating = await client.post(
        f"/items/{item_id}/attributes/rating",
        data={"value": "99"},
    )
    assert bad_rating.status_code == 422

    # Inventory grid view respects cover_aspect: portrait
    inv_grid = await client.get("/inventory?domain=boardgames&view=grid")
    assert inv_grid.status_code == 200
    assert 'data-cover-aspect="portrait"' in inv_grid.text
    assert 'data-attr-type="rating"' in inv_grid.text
    assert 'data-attr-type="svg_badge"' in inv_grid.text

    # Item detail drawer
    drawer_resp = await client.get(f"/items/{item_id}/drawer")
    assert drawer_resp.status_code == 200
    assert 'aria-label="5/5"' in drawer_resp.text
    assert "(5/5)" in drawer_resp.text
    assert "/api/plugins/boardgames/badges/coop" in drawer_resp.text
    assert "lightbulb" not in drawer_resp.text

    # Full item detail view (specs + inline edit form)
    detail_resp = await client.get(f"/items/{item_id}")
    assert detail_resp.status_code == 200
    assert 'data-attr-type="color"' in detail_resp.text
    assert 'data-attr-type="date"' in detail_resp.text
    assert "fcp-hex-field" in detail_resp.text
    assert 'data-attr-type="rating"' in detail_resp.text
    assert 'type="date"' in detail_resp.text
    assert 'data-attr-type="svg_badge"' in detail_resp.text

    # Capture manual form inputs on /items/capture
    capture_resp = await client.get("/items/capture?domain=boardgames")
    assert capture_resp.status_code == 200
    assert "fcp-hex-field" in capture_resp.text
    assert 'data-attr-type="rating"' in capture_resp.text
    assert 'type="date"' in capture_resp.text
    assert 'data-attr-type="svg_badge"' in capture_resp.text
