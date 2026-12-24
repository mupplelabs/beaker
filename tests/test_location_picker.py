from __future__ import annotations

import json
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
    db_path = data_dir / "beaker_loc_picker.db"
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


@pytest.mark.asyncio
async def test_location_picker_rendered_across_item_drawer_and_capture(client: AsyncClient) -> None:
    # Create Room -> Cabinet (with photo) -> Bin (with visual_bbox)
    room_res = await client.post(
        "/api/locations",
        json={"name": "Keller", "hierarchy_type": "room"},
    )
    assert room_res.status_code == 201
    room = room_res.json()

    cab_res = await client.post(
        "/api/locations",
        json={
            "name": "Sortimentsschrank A",
            "parent_id": room["id"],
            "hierarchy_type": "cabinet",
            "image_path": "/uploads/test-cab.jpg",
        },
    )
    assert cab_res.status_code == 201
    cab = cab_res.json()
    session_factory = get_session_factory()
    async with session_factory() as session:
        from app.models import StorageLocation
        db_cab = await session.get(StorageLocation, cab["id"])
        assert db_cab is not None
        db_cab.image_path = "/uploads/test-cab.jpg"
        await session.commit()

    bin_res = await client.post(
        "/api/locations",
        json={
            "name": "Fach A1",
            "parent_id": cab["id"],
            "hierarchy_type": "drawer",
            "visual_bbox": {"x": 0.1, "y": 0.15, "w": 0.25, "h": 0.2},
        },
    )
    assert bin_res.status_code == 201
    bin_loc = bin_res.json()

    # Create unassigned item
    item_res = await client.post(
        "/api/items",
        json={"name": "NE555 Timer", "unit": "pcs", "initial_quantity": 5},
    )
    assert item_res.status_code == 201
    item_id = item_res.json()["id"]

    # 1. /items/{id} uses location_picker.html
    detail_html = (await client.get(f"/items/{item_id}")).text
    assert 'data-testid="location-picker"' in detail_html
    assert 'data-picker-id="assign-first-loc"' in detail_html
    assert 'data-testid="lp-mode-cascade"' in detail_html
    assert 'data-testid="lp-mode-visual"' in detail_html
    assert 'data-testid="lp-stage-room"' in detail_html
    assert 'data-testid="lp-stage-cabinet"' in detail_html
    assert 'data-testid="lp-stage-bin"' in detail_html
    assert 'data-testid="lp-visual-room"' in detail_html
    assert 'data-testid="lp-visual-cabinet"' in detail_html
    assert "window.__beakerLocCatalog =" in detail_html
    assert json.dumps("/uploads/test-cab.jpg") in detail_html
    assert '"visual_bbox"' in detail_html

    # 2. /items/{id}/drawer uses location_picker.html
    drawer_html = (await client.get(f"/items/{item_id}/drawer")).text
    assert 'data-testid="location-picker"' in drawer_html
    assert f'data-picker-id="drawer-assign-loc-{item_id}"' in drawer_html

    # 3. /items/capture uses location_picker.html for capture-target-bin, manual, filament, literature
    capture_html = (await client.get("/items/capture")).text
    assert 'data-picker-id="capture-target-bin"' in capture_html
    assert 'data-picker-id="manual-item-location"' in capture_html
    assert 'data-picker-id="filament-location"' in capture_html
    assert 'data-picker-id="literature-location"' in capture_html

    # 4. Submitting stock assignment from picker's hidden select works
    adjust_res = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(bin_loc["id"]),
            "delta": "5",
        },
        follow_redirects=True,
    )
    assert adjust_res.status_code == 200
    assert "Fach A1" in adjust_res.text
