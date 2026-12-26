from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    get_i18n_service,
    get_plugin_loader_service,
)


def _create_test_plugin(custom_plugins_dir: Path, name: str, display_name: str) -> Path:
    plugin_dir = custom_plugins_dir / name
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.yaml").write_text(
        f"""name: {name}
version: "0.1.0"
display_name: {display_name}
description: Test plugin {name}
icon: package
default_unit: pcs
categories_file: categories.yaml
attributes:
  - key: artist
    type: string
    label_key: plugins.{name}.attributes.artist
    show_in_table: true
""",
        encoding="utf-8",
    )
    (plugin_dir / "categories.yaml").write_text(
        f"""plugin_type: {name}
categories:
  - slug: {name}_default
    name_en: {display_name}
    name_de: {display_name}
""",
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps(
            {
                "plugins": {
                    name: {
                        "display_name": display_name,
                        "attributes": {"artist": "Artist"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.fixture()
async def slot_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    vinyl_dir = _create_test_plugin(custom_plugins_dir, "vinyl", "Vinyl Records")
    seeds_dir = _create_test_plugin(custom_plugins_dir, "seeds", "Garden Seeds")

    db_path = data_dir / "beaker_template_slots.db"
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
    get_plugin_loader_service().reload_plugins()
    get_i18n_service().reload()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(
            session, custom_plugins_dir=custom_plugins_dir
        )
        vinyl_item = Item(
            name="Kind of Blue",
            code="VNL-001",
            plugin_type="vinyl",
            unit="pcs",
            attributes={"artist": "Miles Davis"},
        )
        seeds_item = Item(
            name="Roma Tomato",
            code="SED-001",
            plugin_type="seeds",
            unit="pcs",
            attributes={"artist": "Heirloom"},
        )
        session.add_all([vinyl_item, seeds_item])
        await session.commit()
        await session.refresh(vinyl_item)
        await session.refresh(seeds_item)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield {
            "client": ac,
            "vinyl_dir": vinyl_dir,
            "seeds_dir": seeds_dir,
            "vinyl_id": vinyl_item.id,
            "seeds_id": seeds_item.id,
        }

    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()


@pytest.mark.asyncio
async def test_plugin_template_slots_fallback_to_generic(slot_client):
    ac: AsyncClient = slot_client["client"]
    resp = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert resp.status_code == 200
    body = resp.text
    assert "Kind of Blue" in body
    assert "Miles Davis" in body
    assert "custom-vinyl-left-slot" not in body
    assert "custom-vinyl-right-slot" not in body
    assert "custom-vinyl-edit-slot" not in body


@pytest.mark.asyncio
async def test_plugin_template_slots_partial_override_left_only(slot_client):
    ac: AsyncClient = slot_client["client"]
    vinyl_dir: Path = slot_client["vinyl_dir"]
    t_dir = vinyl_dir / "templates"
    t_dir.mkdir(parents=True, exist_ok=True)
    (t_dir / "left.html").write_text(
        '<div data-slot="custom-vinyl-left-slot">{{ icon("package", size=14) }} {{ item.name }}</div>',
        encoding="utf-8",
    )
    get_plugin_loader_service().reload_plugins()

    resp = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert resp.status_code == 200
    body = resp.text
    assert 'data-slot="custom-vinyl-left-slot"' in body
    # Right and edit slots still fall back to core generic partials
    assert "item-detail-stock-audit-pane" in body
    assert "item-detail-edit-form" in body


@pytest.mark.asyncio
async def test_plugin_template_slots_full_override_and_core_partial_include(slot_client):
    ac: AsyncClient = slot_client["client"]
    vinyl_dir: Path = slot_client["vinyl_dir"]
    t_dir = vinyl_dir / "templates"
    t_dir.mkdir(parents=True, exist_ok=True)
    (t_dir / "left.html").write_text(
        '<div data-slot="custom-vinyl-left-slot">LEFT {{ item.code }}</div>',
        encoding="utf-8",
    )
    (t_dir / "right.html").write_text(
        '<div data-slot="custom-vinyl-right-slot">RIGHT</div>\n'
        '{% include "partials/detail_views/_stock_locations_card.html" %}',
        encoding="utf-8",
    )
    (t_dir / "edit.html").write_text(
        '<div data-slot="custom-vinyl-edit-slot"><input name="name" value="{{ item.name }}"></div>',
        encoding="utf-8",
    )
    get_plugin_loader_service().reload_plugins()

    resp = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert resp.status_code == 200
    body = resp.text
    assert 'data-slot="custom-vinyl-left-slot"' in body
    assert 'data-slot="custom-vinyl-right-slot"' in body
    assert 'data-slot="custom-vinyl-edit-slot"' in body
    # Verify core partial included inside custom right.html rendered cleanly
    assert 'id="item-detail-stock-card"' in body or "stock" in body.lower()


@pytest.mark.asyncio
async def test_plugin_template_slots_isolated_between_plugins(slot_client):
    ac: AsyncClient = slot_client["client"]
    for domain, marker in (("vinyl", "VINYL-ONLY-SLOT"), ("seeds", "SEEDS-ONLY-SLOT")):
        t_dir = slot_client[f"{domain}_dir"] / "templates"
        t_dir.mkdir(parents=True, exist_ok=True)
        (t_dir / "left.html").write_text(f"<div>{marker}</div>", encoding="utf-8")
    get_plugin_loader_service().reload_plugins()

    r_vinyl = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert r_vinyl.status_code == 200
    assert "VINYL-ONLY-SLOT" in r_vinyl.text
    assert "SEEDS-ONLY-SLOT" not in r_vinyl.text

    r_seeds = await ac.get(f"/items/{slot_client['seeds_id']}")
    assert r_seeds.status_code == 200
    assert "SEEDS-ONLY-SLOT" in r_seeds.text
    assert "VINYL-ONLY-SLOT" not in r_seeds.text


@pytest.mark.asyncio
async def test_plugin_template_slots_reload_and_cache_invalidation(slot_client):
    ac: AsyncClient = slot_client["client"]
    vinyl_dir: Path = slot_client["vinyl_dir"]
    t_dir = vinyl_dir / "templates"
    t_dir.mkdir(parents=True, exist_ok=True)
    left_file = t_dir / "left.html"
    left_file.write_text('<div data-slot="temp-slot">V1</div>', encoding="utf-8")
    get_plugin_loader_service().reload_plugins()

    r1 = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert r1.status_code == 200
    assert 'data-slot="temp-slot"' in r1.text

    # Remove override and reload: Jinja cache must be cleared so generic fallback renders
    left_file.unlink()
    t_dir.rmdir()
    get_plugin_loader_service().reload_plugins()

    r2 = await ac.get(f"/items/{slot_client['vinyl_id']}")
    assert r2.status_code == 200
    assert 'data-slot="temp-slot"' not in r2.text
    assert "Miles Davis" in r2.text
