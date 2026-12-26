from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Role, User
from app.services import (
    AuthService,
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from app.services.plugin_service import PluginLoaderService
from app.services.rating_service import RatingError, RatingService


def _create_rated_plugin(custom_plugins_dir: Path) -> Path:
    plugin_dir = custom_plugins_dir / "recipes"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.yaml").write_text(
        """name: recipes
version: "0.1.0"
display_name: Recipes
icon: book
default_unit: pcs
views:
  enabled: [list, grid]
  default: list
actions:
  item_row: [rating, stock_adjust, detail]
capabilities:
  rating:
    enabled: true
    max: 5
attributes:
  - key: cuisine
    type: string
    show_in_table: true
""",
        encoding="utf-8",
    )
    (plugin_dir / "categories.yaml").write_text(
        "plugin_type: recipes\ncategories:\n  - slug: recipes\n    name_en: Recipes\n",
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps({"plugins": {"recipes": {"display_name": "Recipes"}}}),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.fixture()
async def rating_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_rated_plugin(custom_plugins_dir)

    db_path = data_dir / "beaker_rating.db"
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
        yield client

    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()


def test_manifest_rating_capability_parsing(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom_plugins"
    _create_rated_plugin(custom_dir)
    loader = PluginLoaderService(
        plugins_dir=tmp_path / "empty_builtin",
        custom_plugins_dir=custom_dir,
    )
    assert loader.has_rating("recipes") is True
    assert loader.get_rating_max("recipes") == 5
    assert loader.has_rating("nonexistent") is False


@pytest.mark.asyncio
async def test_multi_user_community_rating_flow(rating_client: AsyncClient) -> None:
    async with get_session_factory()() as session:
        await AuthService.bootstrap_defaults(session)
        role = Role(name="voter", permissions_json=["item:read"])
        session.add(role)
        await session.flush()
        user2 = User(
            username="voter2",
            display_name="Voter Two",
            password_hash="x",
            role_id=role.id,
        )
        session.add(user2)
        cat = Category(plugin_type="recipes", name="Recipes", slug="recipes")
        session.add(cat)
        await session.flush()

        item = await InventoryService.create_item(
            session,
            name="Sourdough Bread",
            plugin_type="recipes",
            category_id=cat.id,
            unit="pcs",
            attributes={"cuisine": "Bakery"},
            user_id=1,
        )
        # Non-rating domain item to test rejection
        elec_item = await InventoryService.create_item(
            session,
            name="10k Resistor",
            plugin_type="electronics",
            unit="pcs",
            user_id=1,
        )
        await session.commit()
        item_id = item.id
        user2_id = user2.id
        elec_id = elec_item.id

    # User 1 votes 5 via HTTP HTMX endpoint (rating_widget)
    r1 = await rating_client.post(
        f"/items/{item_id}/rate",
        data={"score": "5", "view_mode": "rating_widget"},
        headers={"HX-Request": "true"},
    )
    assert r1.status_code == 200
    assert "5.0" in r1.text
    assert "(1)" in r1.text
    assert "Your rating: 5/5" in r1.text

    # User 2 votes 2 via RatingService -> avg 3.5 (2 votes)
    async with get_session_factory()() as session:
        s2 = await RatingService.rate_item(
            session, item_id=item_id, user_id=user2_id, score=2
        )
        await session.commit()
        assert s2["avg"] == 3.5
        assert s2["count"] == 2
        assert s2["user_score"] == 2

        # Clearing user 2's vote -> avg 5.0 (1 vote)
        s2_clear = await RatingService.rate_item(
            session, item_id=item_id, user_id=user2_id, score=0
        )
        await session.commit()
        assert s2_clear["avg"] == 5.0
        assert s2_clear["count"] == 1
        assert s2_clear["user_score"] is None

        with pytest.raises(RatingError):
            await RatingService.rate_item(
                session, item_id=elec_id, user_id=1, score=4
            )

    # User 1 updates vote to 3 via HTMX inventory_row
    r2 = await rating_client.post(
        f"/items/{item_id}/rate",
        data={"score": "3", "view_mode": "inventory_row"},
        headers={"HX-Request": "true"},
    )
    assert r2.status_code == 200
    assert f'id="inv-item-row-{item_id}"' in r2.text
    assert "3.0" in r2.text

    # Out-of-range score rejected with 422
    bad = await rating_client.post(f"/items/{item_id}/rate", data={"score": "9"})
    assert bad.status_code == 422

    # Rendered across inventory list, grid, drawer, and detail
    for url in (
        "/inventory?domain=recipes&view=list",
        "/inventory?domain=recipes&view=grid",
        f"/items/{item_id}/drawer",
        f"/items/{item_id}",
    ):
        resp = await rating_client.get(url)
        assert resp.status_code == 200
        assert f'data-testid="community-rating-{item_id}"' in resp.text
        assert "3.0" in resp.text

    # Drawer uses a distinct element ID so HTMX does not target the background table row
    drawer_resp = await rating_client.get(f"/items/{item_id}/drawer")
    assert f'id="community-rating-drawer-{item_id}"' in drawer_resp.text
    assert f'hx-target="#community-rating-drawer-{item_id}"' in drawer_resp.text
    assert "drawer_rating_widget" in drawer_resp.text

    # Rating from the drawer preserves the drawer ID and triggers table refresh
    r_drawer = await rating_client.post(
        f"/items/{item_id}/rate",
        data={"score": "4", "view_mode": "drawer_rating_widget"},
        headers={"HX-Request": "true"},
    )
    assert r_drawer.status_code == 200
    assert r_drawer.headers.get("HX-Trigger") == "beakerItemUpdated"
    assert f'id="community-rating-drawer-{item_id}"' in r_drawer.text
    assert f'hx-target="#community-rating-drawer-{item_id}"' in r_drawer.text
    assert "Your rating: 4/5" in r_drawer.text
