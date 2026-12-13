from __future__ import annotations

import io
from pathlib import Path

from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Category,
    FillLevel,
    Item,
    ItemPreviewMode,
    LocationType,
    RestockStatus,
    StorageLocation,
)
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    ImageService,
    InventoryService,
    get_footprint_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)
from plugins.fasteners.schema import (
    extract_fastener_attributes_from_text,
    infer_fastener_category_slug,
)


def _make_rgb_jpeg(width: int = 240, height: int = 180) -> bytes:
    img = Image.new("RGB", (width, height), color=(32, 64, 96))
    # Paint a bright quadrant so cropped region is distinct
    for x in range(20, 100):
        for y in range(20, 90):
            img.putpixel((x, y), (220, 180, 50))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase2_24_13.db"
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
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_footprint_service().reload()
    get_i18n_service().reload()


def test_fasteners_plugin_discovery_locales_and_text_parser() -> None:
    p_srv = get_plugin_loader_service()
    p_srv.reload_plugins()
    fasteners = p_srv.get_plugin("fasteners")
    assert fasteners is not None
    assert fasteners.icon == "wrench"
    cols = p_srv.get_table_columns("fasteners")
    assert [c["key"] for c in cols] == ["thread", "length", "head_type", "drive", "material"]

    t_srv = get_tool_loader_service()
    t_srv.reload_tools()
    chart_tool = t_srv.get_tool("fasteners", "metric_thread_chart")
    assert chart_tool is not None
    assert chart_tool.mode == "table"
    assert len(chart_tool.table_rows) >= 10

    i18n = get_i18n_service()
    i18n.reload()
    assert i18n.translate("plugins.fasteners.display_name", locale="de") == "Eisenwaren & Schrauben"
    assert i18n.translate("fill_level.LOW_short", locale="de") == "WENIG"

    parsed = extract_fastener_attributes_from_text("100x DIN 912 M3x12 A2 Torx T10 Zylinderschraube")
    assert parsed["thread"] == "M3"
    assert parsed["length"] == "12 mm"
    assert parsed["standard"] == "DIN 912"
    assert parsed["head_type"] == "Socket Cap"
    assert parsed["drive"] == "TORX T10"
    assert parsed["material"] == "A2 Stainless"
    assert infer_fastener_category_slug("M3 brass heat-set insert") == "fasteners.inserts_rivets"


@pytest.mark.asyncio
async def test_fasteners_inventory_columns_and_fill_level_quick_actions(
    client: AsyncClient,
) -> None:
    # Create a Fastener bin and M3x12 fastener item via API
    loc_resp = await client.post("/api/locations", json={"name": "Hardware Rack M3"})
    assert loc_resp.status_code == 201
    loc_id = loc_resp.json()["id"]

    create_resp = await client.post(
        "/api/items",
        json={
            "name": "DIN 912 M3x12 Cylinder Head Screw",
            "plugin_type": "fasteners",
            "category_slug": "fasteners.screws_bolts.machine",
            "storage_location_id": loc_id,
            "initial_quantity": 100,
            "fill_level": "FULL",
            "attributes": {
                "thread": "M3",
                "length": "12 mm",
                "head_type": "Socket Cap",
                "drive": "Hex / Allen",
                "standard": "DIN 912",
                "material": "A2 Stainless",
            },
        },
    )
    assert create_resp.status_code == 201
    item_id = create_resp.json()["id"]

    # 1. /inventory?domain=fasteners renders dynamic fastener columns + 4 fill-level quick buttons
    inv_resp = await client.get("/inventory?domain=fasteners")
    assert inv_resp.status_code == 200
    html = inv_resp.text
    assert 'data-plugin-columns="thread,length,head_type,drive,material"' in html
    assert "M3" in html
    assert "12 mm" in html
    assert "A2 Stainless" in html
    assert "fill-btn-full is-active" in html

    # 2. Tap LOW fill-level quick button via HTMX POST /stocks/adjust -> sets FillLevel.LOW & RestockStatus.NEEDED!
    low_resp = await client.post(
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
    assert low_resp.status_code == 200
    assert "fill-btn-low is-active" in low_resp.text
    assert "Low Stock" in low_resp.text or "badge-warn" in low_resp.text

    session_factory = get_session_factory()
    async with session_factory() as session:
        refreshed = await session.get(Item, item_id)
        assert refreshed is not None
        assert refreshed.restock_status == RestockStatus.NEEDED

    # 3. Tap FULL fill-level quick button -> clears low-stock alert back to RestockStatus.OK
    full_resp = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(item_id),
            "storage_location_id": str(loc_id),
            "delta": "0",
            "fill_level": "FULL",
            "view_mode": "item_drawer",
        },
        headers={"HX-Request": "true"},
    )
    assert full_resp.status_code == 200
    assert "fill-btn-full is-active" in full_resp.text
    assert "metric_thread_chart" in full_resp.text  # Contextual Fasteners thread chart tool!

    async with session_factory() as session:
        refreshed_ok = await session.get(Item, item_id)
        assert refreshed_ok is not None
        assert refreshed_ok.restock_status == RestockStatus.OK


@pytest.mark.asyncio
async def test_annotated_collection_tray_bboxes_and_selectable_item_preview_mode(
    client: AsyncClient,
) -> None:
    settings = get_settings()
    settings.uploads_dir.mkdir(parents=True, exist_ok=True)

    # Save a real tray overview photo and an item full photo into uploads/
    tray_bytes = _make_rgb_jpeg(300, 200)
    (settings.uploads_dir / "tray_ic_foam.jpg").write_bytes(tray_bytes)
    (settings.uploads_dir / "item_full_upload.jpg").write_bytes(tray_bytes)

    # 1. Create a COLLECTION StorageLocation via API and attach tray photo
    tray_resp = await client.post(
        "/api/locations",
        json={
            "name": "Op-Amp Foam Tray #1",
            "description": "ESD foam tray with DIP-8 analog ICs",
            "location_type": "COLLECTION",
        },
    )
    assert tray_resp.status_code == 201
    tray_id = tray_resp.json()["id"]
    assert tray_resp.json()["location_type"] == "COLLECTION"

    session_factory = get_session_factory()
    async with session_factory() as session:
        tray_loc = await session.get(StorageLocation, tray_id)
        assert tray_loc is not None
        assert tray_loc.location_type == LocationType.COLLECTION
        tray_loc.image_path = "/uploads/tray_ic_foam.jpg"

        ic_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.ics.analog")
            )
        ).scalar_one()
        tl072 = Item(
            plugin_type="electronics",
            code="ITM-TL072",
            name="TL072CP Dual JFET Op-Amp",
            category_id=ic_cat.id,
            unassigned_quantity=6.0,
            image_path="/uploads/item_full_upload.jpg",
            preview_mode=ItemPreviewMode.FOOTPRINT,
            attributes={"mpn": "TL072CP", "package": "DIP-8", "footprint": "Package_DIP:DIP-8_W7.62mm"},
        )
        session.add(tl072)
        await session.commit()
        tl072_id = tl072.id

    # 2. Annotate a bounding box on the collection tray linking TL072CP
    ann_resp = await client.post(
        f"/api/locations/{tray_id}/annotations",
        json={
            "x": 0.10,
            "y": 0.15,
            "w": 0.25,
            "h": 0.30,
            "item_id": tl072_id,
            "label": "TL072CP",
        },
    )
    assert ann_resp.status_code == 201
    ann_data = ann_resp.json()
    assert ann_data["ok"] is True
    ann_id = ann_data["annotation"]["id"]
    assert len(ann_data["collection_annotations"]) == 1

    # Verify auto-cropped image was created from the tray photo & ItemStock linked
    async with session_factory() as session:
        summary_fp = await InventoryService.get_item_summary(session, tl072_id)
        assert summary_fp is not None
        assert summary_fp.item.crop_image_path is not None
        assert summary_fp.item.crop_image_path.startswith("/uploads/crop_")
        assert ImageService.resolve_upload_url(summary_fp.item.crop_image_path) is not None
        assert len(summary_fp.stocks) == 1
        assert summary_fp.stocks[0][1].id == tray_id

        # Mode 1 (default): FOOTPRINT -> uses offline KiCad footprint SVG/PNG
        assert summary_fp.item.preview_mode == ItemPreviewMode.FOOTPRINT
        assert "/api/footprints/image?path=" in (summary_fp.effective_thumb_url or "")
        assert summary_fp.thumb_is_footprint is True

    # 3. Switch preview_mode to CROP via HTMX drawer switcher
    crop_mode_resp = await client.post(
        f"/items/{tl072_id}/preview-mode",
        data={"preview_mode": "CROP"},
        headers={"HX-Request": "true"},
    )
    assert crop_mode_resp.status_code == 200
    assert "/uploads/crop_" in crop_mode_resp.text

    # 4. Switch preview_mode to UPLOAD via JSON API
    up_mode_resp = await client.post(
        f"/api/items/{tl072_id}/preview-mode",
        json={"preview_mode": "UPLOAD"},
    )
    assert up_mode_resp.status_code == 200
    assert up_mode_resp.json()["effective_thumb_url"] == "/uploads/item_full_upload.jpg"

    # 5. Verify GET /locations/{tray_id} renders interactive collectionTrayStage & openItemDrawer
    loc_page = await client.get(f"/locations/{tray_id}")
    assert loc_page.status_code == 200
    assert "collectionTrayStage" in loc_page.text
    assert "TL072CP" in loc_page.text
    assert "openItemDrawer(ann.item_id)" in loc_page.text

    # 6. Delete annotation cleanly
    del_ann = await client.delete(f"/api/locations/{tray_id}/annotations/{ann_id}")
    assert del_ann.status_code == 200
    assert del_ann.json()["collection_annotations"] == []
