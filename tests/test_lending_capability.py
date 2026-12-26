from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, Role, StockTransaction, User
from app.services import (
    AuthService,
    CategoryResolverService,
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


def _create_tools_plugin(custom_plugins_dir: Path, *, lending: bool = True) -> Path:
    plugin_dir = custom_plugins_dir / "tools"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    lending_line = "  lending: true\n" if lending else "  lending: false\n"
    (plugin_dir / "manifest.yaml").write_text(
        f"""name: tools
version: "0.1.0"
display_name: Workshop Tools
display_name_key: plugins.tools.display_name
description: Shared workshop tools and test equipment
icon: wrench
default_unit: pcs
categories_file: categories.yaml
views:
  enabled: [list, grid]
  default: list
  card:
    subtitle: brand
    badges: [serial]
capabilities:
{lending_line}attributes:
  - key: brand
    type: string
    label_key: plugins.tools.attributes.brand
    show_in_table: true
  - key: serial
    type: string
    label_key: plugins.tools.attributes.serial
""",
        encoding="utf-8",
    )
    (plugin_dir / "categories.yaml").write_text(
        """plugin_type: tools
categories:
  - slug: tools
    name_en: Tools
    name_de: Werkzeuge
""",
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "tools": {
                        "display_name": "Workshop Tools",
                        "attributes": {"brand": "Brand", "serial": "Serial"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return plugin_dir


async def _setup_lending_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_mode: str):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_tools_plugin(custom_plugins_dir, lending=True)
    db_url = f"sqlite+aiosqlite:///{data_dir / 'lending.db'}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    monkeypatch.setenv("CUSTOM_PLUGINS_DIR", str(custom_plugins_dir))

    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()

    factory = get_session_factory()
    async with factory() as s:
        await AuthService.bootstrap_defaults(s)
        await CategoryResolverService.seed_all_plugins(s)
        roles = {r.name: r for r in (await s.execute(select(Role))).scalars().all()}
        users = {}
        for name in ("alice", "bob", "carol"):
            u = User(
                username=name,
                display_name=name.title(),
                role_id=roles["maintainer" if name == "carol" else "member"].id,
                password_hash=AuthService.hash_secret("pass"),
                is_active=True,
            )
            s.add(u)
            users[name] = u
        await s.commit()
        for u in users.values():
            await s.refresh(u)

        loc = await InventoryService.create_location(s, name="Tool Wall")
        cat_tools = (await s.execute(select(Category).where(Category.slug == "tools"))).scalar_one()
        cat_elec = (await s.execute(select(Category).where(Category.slug == "electronics"))).scalar_one()

        tool_item = await InventoryService.create_item(
            s,
            name="Fluke 87V Multimeter",
            plugin_type="tools",
            category_id=cat_tools.id,
            storage_location_id=loc.id,
            initial_quantity=1.0,
            attributes={"brand": "Fluke", "serial": "SN-87V-42"},
            user_id=users["alice"].id,
        )
        elec_item = await InventoryService.create_item(
            s,
            name="10k Resistor",
            plugin_type="electronics",
            category_id=cat_elec.id,
            storage_location_id=loc.id,
            initial_quantity=10.0,
            attributes={},
            user_id=users["alice"].id,
        )
        ids = {"tool": tool_item.id, "elec": elec_item.id, **{k: v.id for k, v in users.items()}}

    app = create_app()
    return app, ids, factory


@pytest.fixture()
async def lending_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, ids, factory = await _setup_lending_env(tmp_path, monkeypatch, "disabled")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield client, ids, factory
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()


@pytest.fixture()
async def lending_rbac_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, ids, _ = await _setup_lending_env(tmp_path, monkeypatch, "local")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield client, ids
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service.cache_clear()
    get_tool_loader_service.cache_clear()
    get_i18n_service.cache_clear()


async def test_manifest_lending_capability_flags(lending_env) -> None:
    loader = get_plugin_loader_service()
    assert loader.has_lending("literature") is True
    assert loader.has_lending("tools") is True
    assert loader.has_lending("electronics") is False
    assert loader.has_lending("nonexistent") is False


async def test_generic_lending_workflow_ui_and_audit(lending_env) -> None:
    c, ids, factory = lending_env
    tool_id = ids["tool"]
    elec_id = ids["elec"]

    # Non-lending domain is rejected with 404
    assert (await c.post(f"/items/{elec_id}/lending/lend", data={})).status_code == 404
    assert (await c.post(f"/items/{elec_id}/lending/return")).status_code == 404

    # Inventory omits normal "Available/On Shelf" badge noise and offers borrow action
    inv = await c.get("/inventory?domain=tools")
    assert inv.status_code == 200
    assert 'data-lending-status="lent"' not in inv.text
    assert 'data-lending-action="borrow"' in inv.text

    # Lend to Bob via HTMX drawer
    r = await c.post(
        f"/items/{tool_id}/lending/lend",
        data={"borrower_id": str(ids["bob"])},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "Lent to Bob" in r.text
    assert 'data-lending-action="return"' in r.text

    # Duplicate lend returns 409
    assert (await c.post(f"/items/{tool_id}/lending/lend", data={})).status_code == 409

    # Inventory (list + generic grid card) and detail page reflect lent status
    inv = await c.get("/inventory?domain=tools")
    assert 'data-lending-status="lent"' in inv.text
    assert "Lent to Bob" in inv.text
    assert f'data-testid="generic-grid-borrowed-{tool_id}"' in inv.text

    detail = await c.get(f"/items/{tool_id}")
    assert detail.status_code == 200
    assert 'data-testid="generic-lending-card"' in detail.text
    assert "Borrowed by Bob" in detail.text
    assert 'data-testid="generic-lending-history"' in detail.text

    # Return item
    ret = await c.post(
        f"/items/{tool_id}/lending/return",
        headers={"HX-Request": "true"},
    )
    assert ret.status_code == 200
    assert "Available" in ret.text
    assert (await c.post(f"/items/{tool_id}/lending/return")).status_code == 409

    # Verify audit trail rows
    async with factory() as s:
        notes = [
            t.note
            for t in (
                await s.execute(
                    select(StockTransaction).where(StockTransaction.item_id == tool_id)
                )
            ).scalars()
        ]
        assert any(n and n.startswith("[lend] -> Bob") for n in notes)
        assert any(n and n.startswith("[return] <- Bob") for n in notes)
        assert (await s.get(Item, tool_id)).lent_to_user_id is None


async def test_generic_lending_rbac(lending_rbac_env) -> None:
    c, ids = lending_rbac_env
    tool_id = ids["tool"]

    # Guest cannot lend
    c.cookies.clear()
    assert (await c.post(f"/items/{tool_id}/lending/lend", data={})).status_code == 403

    # Member Alice borrows for herself
    c.cookies.set("beaker_user", "alice")
    r = await c.post(f"/items/{tool_id}/lending/lend", data={})
    assert r.status_code == 303

    # Member Bob cannot return Alice's item
    c.cookies.set("beaker_user", "bob")
    assert (await c.post(f"/items/{tool_id}/lending/return")).status_code == 403

    # Maintainer Carol (location:manage) can return it
    c.cookies.set("beaker_user", "carol")
    assert (await c.post(f"/items/{tool_id}/lending/return")).status_code in (200, 303)
