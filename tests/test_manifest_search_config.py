from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, Role, User
from app.services import (
    AuthService,
    InventoryService,
    get_plugin_loader_service,
)
from app.services.plugin_service import PluginLoaderService
from app.services.rating_service import RatingService


def _write_custom_search_plugin(custom_dir: Path) -> None:
    pdir = custom_dir / "boardgames"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "prompt.txt").write_text("Identify board game", encoding="utf-8")
    (pdir / "categories.yaml").write_text("categories: []\n", encoding="utf-8")
    (pdir / "manifest.yaml").write_text(
        """name: boardgames
version: "0.1.0"
display_name: Board Games
icon: box
default_unit: pcs
capabilities:
  rating: true
  rating_max: 5
attributes:
  - key: designer
    type: string
  - key: serial_code
    type: string
    search_normalize: strip_hyphens
  - key: secret_notes
    type: string
    searchable: false
  - key: solo_playable
    type: boolean
search:
  label: "Search board games"
  placeholder: "Title, designer, or serial..."
  status_filter:
    mode: attribute
    attribute: solo_playable
    label: "Solo playable"
  rating_filter: true
  default_sort: rating_desc
  sort_options:
    - updated_desc
    - name_asc
    - rating_desc
    - rating_asc
  facets:
    location: true
    category: false
""",
        encoding="utf-8",
    )


def test_literature_manifest_has_borrowed_status_and_rating_sort():
    loader = get_plugin_loader_service()
    loader.reload_plugins()

    sf = loader.get_status_filter_config("literature")
    assert sf["visible"] is False
    assert sf["mode"] == "hidden"

    assert loader.is_rating_filter_enabled("literature") is True
    sort_opts = loader.get_sort_options("literature")
    assert "rating_desc" in sort_opts
    assert "rating_asc" in sort_opts

    # Electronics has no rating capability, so rating filter & rating sorts must stay off
    assert loader.is_rating_filter_enabled("electronics") is False
    elec_sorts = loader.get_sort_options("electronics")
    assert "rating_desc" not in elec_sorts


def test_custom_manifest_search_config_parsing(tmp_path: Path):
    builtin_dir = Path(__file__).resolve().parents[1] / "plugins"
    custom_dir = tmp_path / "custom_plugins"
    custom_dir.mkdir()
    _write_custom_search_plugin(custom_dir)

    loader = PluginLoaderService(plugins_dir=builtin_dir, custom_plugins_dir=custom_dir)
    loader.reload_plugins()

    assert loader.get_search_label("boardgames") == "Search board games"
    assert loader.get_search_placeholder("boardgames") == "Title, designer, or serial..."

    sf = loader.get_status_filter_config("boardgames")
    assert sf["visible"] is True
    assert sf["mode"] == "attribute"
    assert sf["attribute"] == "solo_playable"
    assert sf["label"] == "Solo playable"

    facets = loader.get_search_facets_config("boardgames")
    assert facets == {"location": True, "category": False}

    assert loader.get_default_sort("boardgames") == "rating_desc"
    assert loader.get_non_searchable_attribute_keys("boardgames") == {"secret_notes"}
    assert loader.get_attribute_search_normalizers("boardgames") == {
        "serial_code": "strip_hyphens"
    }


def test_parse_search_query_rating_tokens():
    q1 = InventoryService.parse_search_query("electronics rating:>=4 resistor")
    assert q1.rating_min == 4.0
    assert q1.rating_unrated is False
    assert q1.free_terms == ["electronics", "resistor"]

    q2 = InventoryService.parse_search_query("rating:unrated")
    assert q2.rating_unrated is True
    assert q2.rating_min is None

    q3 = InventoryService.parse_search_query("rating:3.5+")
    assert q3.rating_min == 3.5


@pytest.mark.asyncio
async def test_search_items_respects_searchable_flag_and_normalizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "search_cfg.db"
    custom_dir = tmp_path / "custom_plugins"
    custom_dir.mkdir()
    _write_custom_search_plugin(custom_dir)

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("CUSTOM_PLUGINS_DIR", str(custom_dir))
    get_settings.cache_clear()
    await configure_engine(f"sqlite+aiosqlite:///{db_path}")
    await init_db()

    loader = get_plugin_loader_service()
    monkeypatch.setattr(loader, "_explicit_custom_plugins_dir", custom_dir)
    loader.reload_plugins()

    try:
        async with get_session_factory()() as session:
            item = Item(
                name="Mage Knight",
                plugin_type="boardgames",
                attributes={
                    "designer": "Vlaada Chvatil",
                    "serial_code": "BG-2026-99",
                    "secret_notes": "hidden_xyz_token",
                    "solo_playable": True,
                },
            )
            session.add(item)
            await session.commit()

            # Normalizer allows searching without hyphens
            hits_serial = await InventoryService.search_items(
                session, query="BG202699", plugin_type="boardgames"
            )
            assert [h.item.name for h in hits_serial] == ["Mage Knight"]

            # Non-searchable attribute is excluded from free-text search
            hits_secret = await InventoryService.search_items(
                session, query="hidden_xyz_token", plugin_type="boardgames"
            )
            assert hits_secret == []
    finally:
        await dispose_engine()
        loader.reload_plugins()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_literature_borrowed_filter_rating_filter_and_sort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "lit_search.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()
    await configure_engine(f"sqlite+aiosqlite:///{db_path}")
    await init_db()

    loader = get_plugin_loader_service()
    loader.reload_plugins()

    try:
        async with get_session_factory()() as session:
            role = Role(name="reader_role", description="Reader", permissions=["inventory:read"])
            session.add(role)
            await session.flush()
            u = User(username="reader1", display_name="Reader One", role_id=role.id)
            session.add(u)
            await session.flush()

            b_high = Item(
                name="The Art of Electronics",
                plugin_type="literature",
                lent_to_user_id=u.id,
            )
            b_low = Item(
                name="Basic Soldering",
                plugin_type="literature",
                lent_to_user_id=None,
            )
            b_unrated = Item(
                name="Unrated Manual",
                plugin_type="literature",
                lent_to_user_id=None,
            )
            session.add_all([b_high, b_low, b_unrated])
            await session.flush()

            await RatingService.rate_item(session, item_id=b_high.id, user_id=u.id, score=5)
            await RatingService.rate_item(session, item_id=b_low.id, user_id=u.id, score=2)
            await session.commit()

        app = create_app()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) Page renders rating filter and sort selector, without redundant Borrowed Only checkbox
            resp = await client.get("/inventory?domain=literature")
            assert resp.status_code == 200
            assert "Borrowed Only" not in resp.text
            assert 'id="inv-filter-rating"' in resp.text
            assert 'id="inv-sort"' in resp.text

            # 2) class=lent_out filters to borrowed items for literature
            resp_borrowed = await client.get("/inventory?domain=literature&class=lent_out")
            assert resp_borrowed.status_code == 200
            assert "The Art of Electronics" in resp_borrowed.text
            assert "Basic Soldering" not in resp_borrowed.text

            # 3) min_rating=4 filters out score 2 and unrated
            resp_rated = await client.get("/inventory?domain=literature&min_rating=4")
            assert resp_rated.status_code == 200
            assert "The Art of Electronics" in resp_rated.text
            assert "Basic Soldering" not in resp_rated.text
            assert "Unrated Manual" not in resp_rated.text

            # 4) sort=rating_desc places 5-star before 2-star, and unrated last
            resp_sorted = await client.get("/inventory?domain=literature&sort=rating_desc")
            assert resp_sorted.status_code == 200
            idx_high = resp_sorted.text.index("The Art of Electronics")
            idx_low = resp_sorted.text.index("Basic Soldering")
            idx_unrated = resp_sorted.text.index("Unrated Manual")
            assert idx_high < idx_low < idx_unrated
    finally:
        await dispose_engine()
        get_settings.cache_clear()
