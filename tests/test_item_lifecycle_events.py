from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Category,
    LocationType,
    Role,
    StockTransaction,
    StorageLocation,
    TransactionReason,
    User,
)
from app.services import (
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from app.services.item_event_service import ItemEventError, ItemEventService
from app.services.lending_service import LendingService


def _create_lending_plugin(custom_plugins_dir: Path) -> Path:
    plugin_dir = custom_plugins_dir / "tools"
    (plugin_dir / "locales").mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.yaml").write_text(
        """name: tools
version: "0.1.0"
display_name: Workshop Tools
icon: wrench
default_unit: pcs
capabilities:
  lending: true
attributes:
  - key: serial
    type: string
""",
        encoding="utf-8",
    )
    (plugin_dir / "categories.yaml").write_text(
        "plugin_type: tools\ncategories:\n  - slug: tools\n    name_en: Tools\n",
        encoding="utf-8",
    )
    (plugin_dir / "locales" / "en.json").write_text(
        json.dumps({"plugins": {"tools": {"display_name": "Workshop Tools"}}}),
        encoding="utf-8",
    )
    return plugin_dir


@pytest.fixture()
async def events_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    custom_plugins_dir = data_dir / "custom_plugins"
    _create_lending_plugin(custom_plugins_dir)

    db_path = data_dir / "beaker_events.db"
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


@pytest.mark.asyncio
async def test_automatic_lifecycle_events_and_legacy_dedup(events_client: AsyncClient) -> None:
    async with get_session_factory()() as session:
        role = Role(name="tech_role", permissions=["*"])
        session.add(role)
        await session.flush()
        user = User(
            username="tech",
            email="tech@example.com",
            display_name="Tech User",
            password_hash="x",
            role_id=role.id,
            is_active=True,
        )
        loc = StorageLocation(
            name="Bench A",
            code="LOC-BENCH-A",
            location_type=LocationType.STANDARD,
        )
        cat = Category(
            name_en="Tools",
            name_de="Werkzeuge",
            slug="tools",
            plugin_type="tools",
        )
        session.add_all([user, loc, cat])
        await session.commit()
        await session.refresh(user)
        await session.refresh(loc)
        await session.refresh(cat)

        item = await InventoryService.create_item(
            session,
            name="Digital Multimeter",
            user_id=user.id,
            plugin_type="tools",
            category_id=cat.id,
            storage_location_id=loc.id,
            initial_quantity=1.0,
        )
        await InventoryService.update_item(
            session,
            item.id,
            name="Digital Multimeter Pro",
            category_id=cat.id,
        )
        await InventoryService.adjust_stock(
            session,
            item_id=item.id,
            storage_location_id=loc.id,
            user_id=user.id,
            delta=2.0,
            reason=TransactionReason.RESTOCK,
            note="Spare units",
        )
        await LendingService.lend(
            session,
            item_id=item.id,
            borrower_id=user.id,
            actor_id=user.id,
        )
        await LendingService.give_back(
            session,
            item_id=item.id,
            actor_id=user.id,
        )

        # Add a legacy unlinked StockTransaction to verify fallback merge without duplicating linked ones
        legacy_tx = StockTransaction(
            item_id=item.id,
            storage_location_id=loc.id,
            user_id=user.id,
            delta=-1.0,
            reason=TransactionReason.USAGE,
            note="Legacy usage",
        )
        session.add(legacy_tx)
        await session.commit()

        timeline = await ItemEventService.list_timeline(session, item_id=item.id, limit=50)
        types = [ev["event_type"] for ev in timeline]
        assert "created" in types
        assert "updated" in types
        assert types.count("stock") == 2  # 1 new adjust_stock + 1 legacy unlinked tx (initial_tx linked to created)
        assert types.count("lending") == 2

        with pytest.raises(ItemEventError):
            await ItemEventService.record_event(
                session,
                item_id=item.id,
                event_type="invalid_type",
                summary="Nope",
            )


@pytest.mark.asyncio
async def test_item_events_endpoints_and_drawer_tab(events_client: AsyncClient) -> None:
    async with get_session_factory()() as session:
        role = Role(name="admin_ev_role", permissions=["*"])
        session.add(role)
        await session.flush()
        user = User(
            username="admin_ev",
            email="admin_ev@example.com",
            display_name="Admin EV",
            password_hash="x",
            role_id=role.id,
            is_active=True,
        )
        cat = Category(
            name_en="Tools",
            name_de="Werkzeuge",
            slug="tools",
            plugin_type="tools",
        )
        session.add_all([user, cat])
        await session.commit()
        await session.refresh(user)
        await session.refresh(cat)

        item = await InventoryService.create_item(
            session,
            name="Oscilloscope",
            user_id=user.id,
            plugin_type="tools",
            category_id=cat.id,
        )
        item_id = item.id

    # Invalid manual event_type -> 422
    bad_resp = await events_client.post(
        f"/items/{item_id}/events",
        data={"event_type": "created", "summary": "Should fail"},
    )
    assert bad_resp.status_code == 422

    # Valid JSON POST -> 201
    post_resp = await events_client.post(
        f"/items/{item_id}/events",
        data={"event_type": "calibration", "summary": "Calibrated 100MHz probes"},
    )
    assert post_resp.status_code == 201
    assert post_resp.json()["event_type"] == "calibration"

    # HTMX POST -> 200 HTML partial with new event
    htmx_resp = await events_client.post(
        f"/items/{item_id}/events",
        data={"event_type": "maintenance", "summary": "Replaced fan filter"},
        headers={"HX-Request": "true"},
    )
    assert htmx_resp.status_code == 200
    assert "Replaced fan filter" in htmx_resp.text
    assert "Calibrated 100MHz probes" in htmx_resp.text

    # GET JSON events filtered by type
    get_resp = await events_client.get(f"/items/{item_id}/events?event_type=calibration")
    assert get_resp.status_code == 200
    payload = get_resp.json()
    assert len(payload["events"]) == 1
    assert payload["events"][0]["summary"] == "Calibrated 100MHz probes"

    # Detail drawer renders Timeline tab & events
    drawer_resp = await events_client.get(f"/items/{item_id}/drawer")
    assert drawer_resp.status_code == 200
    assert 'data-testid="drawer-tab-timeline"' in drawer_resp.text
    assert 'data-testid="item-timeline-panel"' in drawer_resp.text
    assert "Replaced fan filter" in drawer_resp.text
