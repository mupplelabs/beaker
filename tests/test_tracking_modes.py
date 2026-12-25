from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import FillLevel, StorageLocation
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


def _create_tracking_plugins(custom_plugins_dir: Path) -> None:
    # 1. Qualitative fill_level plugin
    fill_dir = custom_plugins_dir / "o_rings"
    (fill_dir / "locales").mkdir(parents=True, exist_ok=True)
    (fill_dir / "manifest.yaml").write_text(
        """name: o_rings
version: "0.1.0"
display_name: O-Rings
icon: circle
default_unit: pcs
views:
  enabled: [list, grid]
  default: list
tracking:
  mode: fill_level
attributes:
  - key: inner_diameter
    type: string
    example: "10 mm"
    show_in_table: true
""",
        encoding="utf-8",
    )
    (fill_dir / "categories.yaml").write_text("- O-Rings\n", encoding="utf-8")
    (fill_dir / "locales" / "en.json").write_text(
        json.dumps({"plugins": {"o_rings": {"display_name": "O-Rings"}}}),
        encoding="utf-8",
    )

    # 2. Quantitative capacity plugin
    cap_dir = custom_plugins_dir / "resin"
    (cap_dir / "locales").mkdir(parents=True, exist_ok=True)
    (cap_dir / "manifest.yaml").write_text(
        """name: resin
version: "0.1.0"
display_name: UV Resin
icon: droplet
default_unit: ml
views:
  enabled: [list, grid]
  default: list
tracking:
  mode: capacity
  capacity_attr: capacity_ml
  remaining_attr: remaining_ml
  consume_steps: [10, 25, 50]
  unit: ml
attributes:
  - key: brand
    type: string
    example: "Elegoo"
    show_in_table: true
  - key: capacity_ml
    type: number
    example: "1000"
  - key: remaining_ml
    type: number
    example: "750"
""",
        encoding="utf-8",
    )
    (cap_dir / "categories.yaml").write_text("- UV Resin\n", encoding="utf-8")
    (cap_dir / "locales" / "en.json").write_text(
        json.dumps({"plugins": {"resin": {"display_name": "UV Resin"}}}),
        encoding="utf-8",
    )

    # 3. Invalid tracking mode falls back to count + filters non-positive steps
    bad_dir = custom_plugins_dir / "misc_parts"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "manifest.yaml").write_text(
        """name: misc_parts
version: "0.1.0"
display_name: Misc Parts
tracking:
  mode: unknown_mode
  consume_steps: [-5, 0, 15]
""",
        encoding="utf-8",
    )


@pytest.fixture
async def tracking_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_tracking_plugins(custom_plugins_dir)

    db_url = f"sqlite+aiosqlite:///{data_dir / 'test.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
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
    yield app, session_factory

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()


@pytest.mark.asyncio
async def test_manifest_tracking_parsing(tracking_env) -> None:
    loader = get_plugin_loader_service()

    o_rings = loader.get_plugin("o_rings")
    assert o_rings is not None
    assert o_rings.tracking.mode == "fill_level"

    resin = loader.get_plugin("resin")
    assert resin is not None
    assert resin.tracking.mode == "capacity"
    assert resin.tracking.capacity_attr == "capacity_ml"
    assert resin.tracking.remaining_attr == "remaining_ml"
    assert resin.tracking.consume_steps == (10.0, 25.0, 50.0)
    assert resin.tracking.unit == "ml"

    misc = loader.get_plugin("misc_parts")
    assert misc is not None
    assert misc.tracking.mode == "count"
    assert misc.tracking.consume_steps == (15.0,)


@pytest.mark.asyncio
async def test_fill_level_tracking_ui_and_adjust(tracking_env) -> None:
    app, session_factory = tracking_env

    async with session_factory() as session:
        loc = StorageLocation(name="Drawer A", code="DRW-A")
        session.add(loc)
        await session.flush()
        item = await InventoryService.create_item(
            session,
            name="M3 Viton O-Ring",
            plugin_type="o_rings",
            unit="pcs",
            storage_location_id=loc.id,
            initial_quantity=1,
            fill_level=FillLevel.FULL,
            attributes={"inner_diameter": "3 mm"},
            user_id=1,
        )
        item_id = item.id
        loc_id = loc.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        inv_resp = await client.get("/inventory?domain=o_rings")
        assert inv_resp.status_code == 200
        assert "fill-level-bar" in inv_resp.text

        drawer_resp = await client.get(f"/items/{item_id}/drawer")
        assert drawer_resp.status_code == 200
        assert "fill-level-bar" in drawer_resp.text

        adj_resp = await client.post(
            "/stocks/adjust",
            data={
                "item_id": str(item_id),
                "storage_location_id": str(loc_id),
                "delta": "0",
                "fill_level": "LOW",
                "view_mode": "inventory_row",
            },
            headers={"HX-Request": "true"},
        )
        assert adj_resp.status_code == 200
        assert "fill-level-bar" in adj_resp.text
        assert 'aria-pressed="true"' in adj_resp.text


@pytest.mark.asyncio
async def test_capacity_tracking_ui_and_consume(tracking_env) -> None:
    app, session_factory = tracking_env

    async with session_factory() as session:
        loc = StorageLocation(name="Shelf R", code="SHF-R")
        session.add(loc)
        await session.flush()
        item = await InventoryService.create_item(
            session,
            name="Elegoo ABS-Like Grey",
            plugin_type="resin",
            unit="ml",
            storage_location_id=loc.id,
            initial_quantity=750,
            attributes={"brand": "Elegoo", "capacity_ml": 1000, "remaining_ml": 750},
            user_id=1,
        )
        item_id = item.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        inv_resp = await client.get("/inventory?domain=resin")
        assert inv_resp.status_code == 200
        assert f'data-testid="capacity-fill-bar-{item_id}"' in inv_resp.text
        assert f'data-testid="capacity-card-bar-{item_id}"' in inv_resp.text
        assert "750 / 1000 ml" in inv_resp.text
        assert "75%" in inv_resp.text

        drawer_resp = await client.get(f"/items/{item_id}/drawer")
        assert drawer_resp.status_code == 200
        assert f'data-capacity-controls="{item_id}"' in drawer_resp.text
        assert "−10 ml" in drawer_resp.text
        assert "−25 ml" in drawer_resp.text
        assert "−50 ml" in drawer_resp.text

        consume_resp = await client.post(
            f"/items/{item_id}/consume",
            data={"amount": "50"},
            headers={"HX-Request": "true"},
        )
        assert consume_resp.status_code == 200
        assert consume_resp.headers.get("HX-Trigger") == "beakerItemUpdated"
        assert "700 / 1000 ml" in consume_resp.text
        assert "70%" in consume_resp.text

        bad_resp = await client.post(
            f"/items/{item_id}/consume",
            data={"amount": "0"},
            headers={"HX-Request": "true"},
        )
        assert bad_resp.status_code == 422
