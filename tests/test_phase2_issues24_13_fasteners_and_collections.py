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


@pytest.mark.asyncio
async def test_fasteners_prompt_crop_analysis_and_inspector_mask(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.llm_service import LLMService

    # 1. Verify plugins/fasteners/prompt.txt forbids piece counting & whole-box collapsing
    prompt_tpl = get_plugin_loader_service().load_prompt_template("fasteners")
    assert prompt_tpl is not None
    assert "NEVER count individual screws" in prompt_tpl
    assert "SEPARATE bounding box" in prompt_tpl
    assert "fill_level" in prompt_tpl

    # 2. Mock Vision-LLM returning two compartments of an assortment box (and trying quantity=42)
    async def _fake_dispatch_multi(*_args, **_kwargs):
        return {
            "components": [
                {
                    "ocr_text": "DIN 912 M4x10",
                    "suggested_name": "Zylinderschraube DIN 912 M4x10 A2",
                    "description": "Innensechskant-Zylinderschraube",
                    "category_slug": "fasteners.screws_bolts.machine",
                    "category_path": ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen", "Maschinenschrauben"],
                    "fill_level": "FULL",
                    "thread": "M4",
                    "length": "10 mm",
                    "standard": "DIN 912",
                    "material": "Edelstahl A2",
                    "head_type": "Zylinderkopf",
                    "drive": "Innensechskant",
                    "quantity": 42,
                    "ymin": 0.10,
                    "xmin": 0.05,
                    "ymax": 0.45,
                    "xmax": 0.45,
                    "confidence": 0.95,
                },
                {
                    "ocr_text": "DIN 934 M4",
                    "suggested_name": "Sechskantmutter DIN 934 M4 A2",
                    "description": "Sechskantmutter",
                    "category_slug": "fasteners.nuts",
                    "category_path": ["Eisenwaren & Verbindungselemente", "Muttern"],
                    "fill_level": "LOW",
                    "thread": "M4",
                    "length": "",
                    "standard": "DIN 934",
                    "material": "Edelstahl A2",
                    "head_type": "Mutter",
                    "drive": "Außensechskant",
                    "quantity": 18,
                    "ymin": 0.50,
                    "xmin": 0.05,
                    "ymax": 0.88,
                    "xmax": 0.45,
                    "confidence": 0.93,
                },
            ]
        }

    monkeypatch.setattr(LLMService, "_dispatch_provider", _fake_dispatch_multi)

    tray_jpeg = _make_rgb_jpeg(320, 240)
    analyze_resp = await client.post(
        "/items/capture/analyze",
        data={
            "plugin_type": "fasteners",
            "prompt_text": "",
        },
        files={"upload_image": ("m4_tray.jpg", tray_jpeg, "image/jpeg")},
        headers={"HX-Request": "true"},
    )
    assert analyze_resp.status_code == 200
    html = analyze_resp.text
    # Domain switcher, Fasteners mask, fill-level buttons, Normteil fields, and Collection Tray card rendered
    assert 'data-testid="capture-inspector-domain-switcher"' in html
    assert 'data-testid="inspector-fasteners-mask-0"' in html
    assert 'data-testid="inspector-fill-btn-0-FULL"' in html
    assert 'data-testid="inspector-fill-btn-0-MEDIUM"' in html
    assert 'data-testid="inspector-fill-btn-0-LOW"' in html
    assert 'data-testid="inspector-fill-btn-0-EMPTY"' in html
    assert 'id="inspector-thread-0"' in html
    assert 'id="inspector-length-0"' in html
    assert 'id="inspector-standard-0"' in html
    assert 'id="inspector-material-0"' in html
    assert 'id="inspector-head-0"' in html
    assert 'id="inspector-drive-0"' in html
    assert 'data-testid="inspector-collection-save-card"' in html
    # Electronics MPN & Footprint hidden via x-show="!isFastenersItem(0)" and x-cloak
    assert 'data-testid="inspector-electronics-mpn-row-0"' in html
    assert 'x-show="!isFastenersItem(0)"' in html

    # Extract staged_image_url to test POST /items/capture/analyze-crop in fasteners mode
    import re as _re

    m_staged = _re.search(r'name="staged_image_url"\s+value="([^"]+)"', html)
    assert m_staged is not None
    staged_url = m_staged.group(1)

    async def _fake_dispatch_crop(*_args, **_kwargs):
        return {
            "ocr_text": "DIN 125 M4",
            "suggested_name": "Unterlegscheibe DIN 125 M4 Edelstahl A2",
            "description": "Flache Scheibe Form A",
            "category_slug": "fasteners.washers",
            "category_path": ["Eisenwaren & Verbindungselemente", "Unterlegscheiben"],
            "fill_level": "MEDIUM",
            "attributes": {
                "thread": "M4",
                "length": "",
                "standard": "DIN 125",
                "material": "Edelstahl A2",
                "head_type": "Unterlegscheibe",
                "drive": "Ohne",
            },
            "confidence": 0.94,
        }

    monkeypatch.setattr(LLMService, "_dispatch_provider", _fake_dispatch_crop)
    crop_resp = await client.post(
        "/items/capture/analyze-crop",
        json={
            "staged_image_url": staged_url,
            "x": 0.1,
            "y": 0.1,
            "w": 0.35,
            "h": 0.35,
            "plugin_type": "fasteners",
        },
    )
    assert crop_resp.status_code == 200
    crop_json = crop_resp.json()
    assert crop_json["ok"] is True
    assert crop_json["plugin_type"] == "fasteners"
    assert crop_json["fill_level"] == "MEDIUM"
    assert crop_json["attributes"]["thread"] == "M4"
    assert crop_json["attributes"]["standard"] == "DIN 125"
    assert crop_json["attributes"]["head_type"] == "Unterlegscheibe"
    assert crop_json["footprint_resolved"]["id"] == ""


@pytest.mark.asyncio
async def test_save_single_fastener_and_collection_tray_with_subcompartments(
    client: AsyncClient,
) -> None:
    import json as _json

    # 1. Create parent shelf location
    parent_resp = await client.post(
        "/api/locations",
        json={"name": "Werkstatt Regal B", "location_type": "STANDARD"},
    )
    assert parent_resp.status_code == 201
    parent_loc_id = parent_resp.json()["id"]

    # 2. Save a single Fastener box/pack via POST /items/create (no electronics MPN/Footprint)
    single_create = await client.post(
        "/items/create",
        data={
            "name": "Senkkopfschraube DIN 7991 M5x20 A2",
            "plugin_type": "fasteners",
            "category_slug": "fasteners.screws_bolts.machine",
            "category_path_str": "Fasteners & Hardware > Screws & Bolts > Machine Screws",
            "storage_location_id": str(parent_loc_id),
            "initial_quantity": "1",
            "fill_level": "MEDIUM",
            "attr_thread": "M5",
            "attr_length": "20 mm",
            "attr_standard": "DIN 7991",
            "attr_material": "Edelstahl A2",
            "attr_head_type": "Senkkopf",
            "attr_drive": "Innensechskant",
            "attr_mpn": "SHOULD_BE_IGNORED",
            "attr_footprint": "SHOULD_BE_IGNORED",
        },
    )
    assert single_create.status_code == 303
    single_item_id = int(single_create.headers["location"].rstrip("/").split("/")[-1])

    session_factory = get_session_factory()
    async with session_factory() as session:
        s_summary = await InventoryService.get_item_summary(session, single_item_id)
        assert s_summary is not None
        assert s_summary.item.plugin_type == "fasteners"
        assert s_summary.primary_fill_level == FillLevel.MEDIUM
        assert s_summary.item.attributes["thread"] == "M5"
        assert s_summary.item.attributes["length"] == "20 mm"
        assert s_summary.item.attributes["standard"] == "DIN 7991"
        assert "mpn" not in s_summary.item.attributes
        assert "footprint" not in s_summary.item.attributes

    # 3. Stage a real tray image and save 3 compartments as LocationType.COLLECTION
    processed = ImageService.normalize_and_compress(_make_rgb_jpeg(360, 240))
    staged_tray_url = ImageService.save_staged_capture(processed)

    batch_resp = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": staged_tray_url,
            "plugin_type": "fasteners",
            "item_count": "3",
            "save_as_collection": "true",
            "collection_name": "M4 Sortimentskasten",
            "collection_parent_location_id": str(parent_loc_id),
            # Compartment 1: FULL
            "include__0": "true",
            "plugin_type__0": "fasteners",
            "name__0": "Zylinderschraube DIN 912 M4x10 A2",
            "category_slug__0": "fasteners.screws_bolts.machine",
            "category_path_str__0": "Fasteners & Hardware > Screws & Bolts > Machine Screws",
            "fill_level__0": "FULL",
            "initial_quantity__0": "1",
            "attr_thread__0": "M4",
            "attr_length__0": "10 mm",
            "attr_standard__0": "DIN 912",
            "attr_material__0": "Edelstahl A2",
            "attr_head_type__0": "Zylinderkopf",
            "attr_drive__0": "Innensechskant",
            "bbox_json__0": _json.dumps([0.08, 0.05, 0.46, 0.34]),
            # Compartment 2: MEDIUM
            "include__1": "true",
            "plugin_type__1": "fasteners",
            "name__1": "Zylinderschraube DIN 912 M4x16 A2",
            "category_slug__1": "fasteners.screws_bolts.machine",
            "category_path_str__1": "Fasteners & Hardware > Screws & Bolts > Machine Screws",
            "fill_level__1": "MEDIUM",
            "initial_quantity__1": "1",
            "attr_thread__1": "M4",
            "attr_length__1": "16 mm",
            "attr_standard__1": "DIN 912",
            "attr_material__1": "Edelstahl A2",
            "attr_head_type__1": "Zylinderkopf",
            "attr_drive__1": "Innensechskant",
            "bbox_json__1": _json.dumps([0.08, 0.36, 0.46, 0.66]),
            # Compartment 3: LOW (triggers RestockStatus.NEEDED)
            "include__2": "true",
            "plugin_type__2": "fasteners",
            "name__2": "Sechskantmutter DIN 934 M4 A2",
            "category_slug__2": "fasteners.nuts",
            "category_path_str__2": "Fasteners & Hardware > Nuts",
            "fill_level__2": "LOW",
            "initial_quantity__2": "1",
            "attr_thread__2": "M4",
            "attr_standard__2": "DIN 934",
            "attr_material__2": "Edelstahl A2",
            "attr_head_type__2": "Mutter",
            "attr_drive__2": "Außensechskant",
            "bbox_json__2": _json.dumps([0.52, 0.05, 0.90, 0.34]),
        },
    )
    assert batch_resp.status_code == 303
    redirect_loc = batch_resp.headers["location"]
    assert redirect_loc.startswith("/locations/")
    collection_id = int(redirect_loc.rstrip("/").split("/")[-1])

    async with session_factory() as session:
        col_loc = await session.get(StorageLocation, collection_id)
        assert col_loc is not None
        assert col_loc.name == "M4 Sortimentskasten"
        assert col_loc.location_type == LocationType.COLLECTION
        assert col_loc.parent_id == parent_loc_id
        assert col_loc.image_path is not None and col_loc.image_path.startswith("/uploads/")
        assert len(col_loc.collection_annotations) == 3

        child_bins = list(
            (
                await session.execute(
                    select(StorageLocation)
                    .where(StorageLocation.parent_id == collection_id)
                    .order_by(StorageLocation.id)
                )
            ).scalars().all()
        )
        assert len(child_bins) == 3
        assert child_bins[0].visual_bbox is not None
        assert child_bins[0].visual_bbox["x"] == pytest.approx(0.05, abs=1e-3)
        assert child_bins[0].visual_bbox["y"] == pytest.approx(0.08, abs=1e-3)

        col_stocks = await InventoryService.get_location_stocks(session, collection_id)
        assert len(col_stocks) == 3
        fills_by_name = {row.item.name: row.stock.fill_level for row in col_stocks}
        assert fills_by_name["Zylinderschraube DIN 912 M4x10 A2"] == FillLevel.FULL
        assert fills_by_name["Zylinderschraube DIN 912 M4x16 A2"] == FillLevel.MEDIUM
        assert fills_by_name["Sechskantmutter DIN 934 M4 A2"] == FillLevel.LOW

        low_nut = next(row.item for row in col_stocks if "DIN 934" in row.item.name)
        assert low_nut.restock_status == RestockStatus.NEEDED
        assert low_nut.preview_mode == ItemPreviewMode.CROP

    # 4. Verify GET /locations/{collection_id} renders interactive tray map + all 3 compartment items
    tray_view = await client.get(f"/locations/{collection_id}")
    assert tray_view.status_code == 200
    assert "M4 Sortimentskasten" in tray_view.text
    assert "collectionTrayStage" in tray_view.text
    assert "Zylinderschraube DIN 912 M4x10 A2" in tray_view.text
    assert "Sechskantmutter DIN 934 M4 A2" in tray_view.text

