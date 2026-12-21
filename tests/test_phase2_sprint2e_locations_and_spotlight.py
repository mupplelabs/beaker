from __future__ import annotations

import io
import json
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService


def _make_cabinet_jpeg(width: int = 640, height: int = 420) -> bytes:
    img = Image.new("RGB", (width, height), (32, 42, 58))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_sprint2e_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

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


async def test_strict_3tier_hierarchy_types_reparenting_and_cycle_guard(
    client: AsyncClient,
) -> None:
    # 1. Valid 3-tier hierarchy: room -> cabinet / shelf -> drawer / bin / collection
    room_a = (
        await client.post(
            "/api/locations",
            json={"name": "Hauptwerkstatt", "hierarchy_type": "room"},
        )
    ).json()
    assert room_a["hierarchy_type"] == "room"

    room_b = (
        await client.post(
            "/api/locations",
            json={"name": "Lagerraum Keller", "hierarchy_type": "room"},
        )
    ).json()

    cab_1 = (
        await client.post(
            "/api/locations",
            json={
                "name": "SMD-Schrank Nord",
                "parent_id": room_a["id"],
                "hierarchy_type": "cabinet",
            },
        )
    ).json()
    assert cab_1["hierarchy_type"] == "cabinet"
    assert cab_1["breadcrumb"] == "Hauptwerkstatt › SMD-Schrank Nord"

    shelf_1 = (
        await client.post(
            "/api/locations",
            json={
                "name": "Schwerlastregal Ost",
                "parent_id": room_b["id"],
                "hierarchy_type": "shelf",
            },
        )
    ).json()
    assert shelf_1["hierarchy_type"] == "shelf"

    drawer_1 = (
        await client.post(
            "/api/locations",
            json={
                "name": "Schublade 01",
                "parent_id": cab_1["id"],
                "hierarchy_type": "drawer",
                "visual_bbox": {"x": 0.1, "y": 0.15, "w": 0.35, "h": 0.22},
            },
        )
    ).json()
    assert drawer_1["hierarchy_type"] == "drawer"
    assert drawer_1["visual_bbox"] == {"x": 0.1, "y": 0.15, "w": 0.35, "h": 0.22}

    organizer = (
        await client.post(
            "/api/locations",
            json={
                "name": "Sortimentskasten M3",
                "parent_id": cab_1["id"],
                "hierarchy_type": "collection",
                "visual_bbox": {"x": 0.5, "y": 0.2, "w": 0.4, "h": 0.3},
            },
        )
    ).json()
    assert organizer["hierarchy_type"] == "collection"
    assert organizer["location_type"] == "COLLECTION"

    # 2. Decoupled types & arbitrary depth (4+ levels) are all allowed
    sub_room = await client.post(
        "/api/locations",
        json={"name": "Sub-Raum", "parent_id": room_a["id"], "hierarchy_type": "room"},
    )
    assert sub_room.status_code == 201

    sub_cab = await client.post(
        "/api/locations",
        json={"name": "Sub-Schrank", "parent_id": cab_1["id"], "hierarchy_type": "cabinet"},
    )
    assert sub_cab.status_code == 201

    loose_drawer = await client.post(
        "/api/locations",
        json={"name": "Lose Schublade", "parent_id": room_a["id"], "hierarchy_type": "drawer"},
    )
    assert loose_drawer.status_code == 201

    # 4th tier under drawer: bin + compartment with custom_type_label
    fourth_bin = await client.post(
        "/api/locations",
        json={
            "name": "Gridfinity-Bin 1",
            "parent_id": drawer_1["id"],
            "hierarchy_type": "bin",
            "custom_type_label": "Gridfinity 2x3",
        },
    )
    assert fourth_bin.status_code == 201
    assert fourth_bin.json()["hierarchy_type"] == "bin"
    assert fourth_bin.json()["custom_type_label"] == "Gridfinity 2x3"

    # 3. Cycle prevention: cannot move room_a under itself, cab_1, or drawer_1
    for invalid_parent in (room_a["id"], cab_1["id"], drawer_1["id"]):
        cyc = await client.put(
            f"/api/locations/{room_a['id']}",
            json={"name": "Hauptwerkstatt", "parent_id": invalid_parent, "hierarchy_type": "room"},
        )
        assert cyc.status_code == 400

    cyc_cab = await client.put(
        f"/api/locations/{cab_1['id']}",
        json={"name": "SMD-Schrank Nord", "parent_id": drawer_1["id"], "hierarchy_type": "cabinet"},
    )
    assert cyc_cab.status_code == 400

    # 4. Valid Re-Parenting: move organizer from cab_1 under shelf_1 (and then directly under room_b)
    moved_org = await client.put(
        f"/api/locations/{organizer['id']}",
        json={
            "name": "Sortimentskasten M3",
            "parent_id": shelf_1["id"],
            "hierarchy_type": "collection",
        },
    )
    assert moved_org.status_code == 200
    moved_data = moved_org.json()
    assert moved_data["parent_id"] == shelf_1["id"]
    assert moved_data["breadcrumb"] == "Lagerraum Keller › Schwerlastregal Ost › Sortimentskasten M3"
    # Stale visual_bbox from old parent cabinet photo is automatically cleared on re-parenting
    assert moved_data["visual_bbox"] is None

    # HTML quick re-parent form endpoint moves organizer directly under room_b
    reparent_form = await client.post(
        f"/locations/{organizer['id']}/reparent",
        data={"parent_id": str(room_b["id"])},
        follow_redirects=False,
    )
    assert reparent_form.status_code == 303
    assert "saved=updated" in reparent_form.headers["location"]


async def test_safe_delete_protects_subcompartments_and_item_stock(
    client: AsyncClient,
) -> None:
    room = (
        await client.post("/api/locations", json={"name": "Raum 1", "hierarchy_type": "room"})
    ).json()
    cab = (
        await client.post(
            "/api/locations",
            json={"name": "Schrank S1", "parent_id": room["id"], "hierarchy_type": "cabinet"},
        )
    ).json()
    sub_bin = (
        await client.post(
            "/api/locations",
            json={"name": "Fach S1-A", "parent_id": cab["id"], "hierarchy_type": "bin"},
        )
    ).json()

    # 1. Even with 0 direct stock on `cab`, deleting `cab` without force MUST block (409) because `sub_bin` exists
    blocked_children_api = await client.delete(f"/api/locations/{cab['id']}")
    assert blocked_children_api.status_code == 409
    detail = blocked_children_api.json()["detail"]
    assert detail["child_count"] == 1
    assert detail["stock_count"] == 0

    blocked_children_form = await client.post(
        f"/locations/{cab['id']}/delete",
        data={"confirm_remove_stock": ""},
        follow_redirects=False,
    )
    assert blocked_children_form.status_code == 303
    assert "delete_blocked=1" in blocked_children_form.headers["location"]

    blocked_page = await client.get(f"/locations/{cab['id']}?delete_blocked=1")
    assert blocked_page.status_code == 200
    assert "openDeleteDialog()" in blocked_page.text
    assert "Unterfach" in blocked_page.text

    # 2. Store an item in `sub_bin` -> deleting `sub_bin` without force ALSO blocks (409) due to ItemStock
    await client.post(
        "/api/items",
        json={
            "name": "BC547B NPN Transistor",
            "category_path": ["Electronics", "Semiconductors"],
            "unit": "pcs",
            "storage_location_id": sub_bin["id"],
            "initial_quantity": 50,
        },
    )
    blocked_stock_api = await client.delete(f"/api/locations/{sub_bin['id']}")
    assert blocked_stock_api.status_code == 409
    assert blocked_stock_api.json()["detail"]["stock_count"] == 1
    assert blocked_stock_api.json()["detail"]["total_quantity"] == 50.0

    # 3. Force-deleting `sub_bin` removes stock and then `cab` (now empty of children & stock) deletes cleanly
    forced_bin = await client.delete(f"/api/locations/{sub_bin['id']}?force=true")
    assert forced_bin.status_code == 200
    assert forced_bin.json()["removed_stock_rows"] == 1

    clean_cab_del = await client.delete(f"/api/locations/{cab['id']}")
    assert clean_cab_del.status_code == 200


async def test_one_click_grid_generator_creates_visual_bboxes_and_qr_codes(
    client: AsyncClient,
) -> None:
    organizer = (
        await client.post(
            "/api/locations",
            json={"name": "SMD Widerstandskasten", "hierarchy_type": "collection"},
        )
    ).json()

    # Generate 2x4 grid via API
    grid_resp = await client.post(
        f"/api/locations/{organizer['id']}/generate-grid",
        json={"rows": 2, "cols": 4, "naming_style": "alpha", "prefix": "Fach"},
    )
    assert grid_resp.status_code == 201
    payload = grid_resp.json()
    assert payload["ok"] is True
    assert payload["count"] == 8
    created = payload["created"]
    assert [c["name"] for c in created] == [
        "Fach A1",
        "Fach A2",
        "Fach A3",
        "Fach A4",
        "Fach B1",
        "Fach B2",
        "Fach B3",
        "Fach B4",
    ]

    for comp in created:
        assert comp["parent_id"] == organizer["id"]
        assert comp["hierarchy_type"] == "bin"
        assert comp["code"] == f"BKR:LOC:{comp['id']}"
        bbox = comp["visual_bbox"]
        assert bbox is not None
        assert 0.0 <= bbox["x"] < 1.0
        assert 0.0 <= bbox["y"] < 1.0
        assert 0.0 < bbox["w"] <= 1.0
        assert 0.0 < bbox["h"] <= 1.0
        assert bbox["x"] + bbox["w"] <= 1.0001
        assert bbox["y"] + bbox["h"] <= 1.0001

    # Row A is above Row B, Col 1 is left of Col 4
    assert created[0]["visual_bbox"]["y"] < created[4]["visual_bbox"]["y"]
    assert created[0]["visual_bbox"]["x"] < created[3]["visual_bbox"]["x"]

    # Verify QR resolution for generated compartments
    qr_check = await client.get("/api/qr/resolve", params={"code": created[5]["code"]})
    assert qr_check.status_code == 200
    assert qr_check.json()["redirect_url"] == f"/locations/{created[5]['id']}"

    # Grid generator also works on any container (including room/drawer/bin)
    room = (await client.post("/api/locations", json={"name": "Testraum", "hierarchy_type": "room"})).json()
    room_grid = await client.post(
        f"/api/locations/{room['id']}/generate-grid",
        json={"rows": 2, "cols": 2, "child_hierarchy_type": "compartment"},
    )
    assert room_grid.status_code == 201
    assert room_grid.json()["count"] == 4
    assert all(c["hierarchy_type"] == "compartment" for c in room_grid.json()["created"])


async def test_accordion_tree_tabs_visual_cabinet_editor_and_spotlight_search(
    client: AsyncClient,
) -> None:
    # Build two rooms so we can verify only the selected branch expands by default
    room_main = (
        await client.post("/api/locations", json={"name": "Elektroniklabor", "hierarchy_type": "room"})
    ).json()
    room_other = (
        await client.post("/api/locations", json={"name": "Mechanikraum", "hierarchy_type": "room"})
    ).json()
    cab_other = (
        await client.post(
            "/api/locations",
            json={"name": "Schraubenschrank", "parent_id": room_other["id"], "hierarchy_type": "cabinet"},
        )
    ).json()

    cab_main = (
        await client.post(
            "/api/locations",
            json={"name": "IC-Magazin West", "parent_id": room_main["id"], "hierarchy_type": "cabinet"},
        )
    ).json()

    # Upload orientation photo to cab_main
    photo_resp = await client.post(
        f"/locations/{cab_main['id']}/photo",
        files={"photo": ("cabinet.jpg", _make_cabinet_jpeg(), "image/jpeg")},
        follow_redirects=False,
    )
    assert photo_resp.status_code == 303

    drawer = (
        await client.post(
            "/api/locations",
            json={"name": "Schublade IC-7", "parent_id": cab_main["id"], "hierarchy_type": "drawer"},
        )
    ).json()

    # Map, move/resize, and persist visual_bbox via Visual Cabinet Editor API
    bbox_put = await client.put(
        f"/api/locations/{drawer['id']}/bbox",
        json={"x": 0.22, "y": 0.34, "w": 0.28, "h": 0.19},
    )
    assert bbox_put.status_code == 200
    assert bbox_put.json()["location"]["visual_bbox"] == {
        "x": 0.22,
        "y": 0.34,
        "w": 0.28,
        "h": 0.19,
    }

    # Configure Pick-by-Light LED mapping on drawer
    hw_resp = await client.post(
        f"/locations/{drawer['id']}/hardware",
        data={"host": "192.168.1.77", "box": "7", "leds": "12, 13", "color": "#22d3ee"},
        follow_redirects=False,
    )
    assert hw_resp.status_code == 303

    # Store an item inside Schublade IC-7
    item_data = (
        await client.post(
            "/api/items",
            json={
                "name": "STM32F405RGT6 MCU",
                "category_path": ["Electronics", "Microcontrollers"],
                "unit": "pcs",
                "storage_location_id": drawer["id"],
                "initial_quantity": 9,
                "attributes": {"mpn": "STM32F405RGT6", "package": "LQFP-64"},
            },
        )
    ).json()
    item_id = item_data["id"]

    # 1. Verify /locations/{drawer_id}: Accordion expands ONLY [room_main, cab_main], NOT room_other / cab_other
    loc_view = await client.get(f"/locations/{drawer['id']}")
    assert loc_view.status_code == 200
    html = loc_view.text
    expected_expanded = json.dumps([room_main["id"], cab_main["id"]])
    assert expected_expanded.replace(" ", "") in html.replace(" ", "").replace("&#34;", '"')
    # Filter pills in German locale
    for pill in ("Alle", "Räume", "Schränke", "Sortimentskästen"):
        assert pill in html
    # Aggregated item count propagates up to Elektroniklabor & IC-Magazin West
    assert "1 Bauteil(e)" in html

    # 2. Verify container view (/locations/{cab_main_id}): 3 clean tabs, Visual Cabinet Stage, NO duplicate photo upload or stock rows
    cab_view = await client.get(f"/locations/{cab_main['id']}")
    assert cab_view.status_code == 200
    cab_html = cab_view.text
    assert "Übersicht &amp; Fächer" in cab_html or "Übersicht & Fächer" in cab_html
    assert "Alle Bauteile im Behälter" in cab_html
    assert "QR-Etiketten &amp; Foto" in cab_html or "QR-Etiketten & Foto" in cab_html
    assert "visualCabinetStage(" in cab_html
    assert "grid-generator-card" in cab_html
    # Stock row for STM32F405RGT6 MCU appears exactly once (only in Tab 2, not duplicated in Tab 1)
    assert len(re.findall(r'data-tray-item-id="' + str(item_id) + r'"', cab_html)) == 1
    # Photo upload endpoint form appears exactly once (only in Tab 3)
    assert cab_html.count(f'action="/locations/{cab_main["id"]}/photo"') == 1

    # 3. Verify Spotlight in Component Search (/omni-search) & Item Detail Drawer (/items/{id}/drawer)
    omni_resp = await client.get("/omni-search", params={"q": "STM32F405RGT6"})
    assert omni_resp.status_code == 200
    assert "spotlight-mini-thumb" in omni_resp.text
    assert 'x="220.0"' in omni_resp.text
    assert 'y="340.0"' in omni_resp.text

    drawer_resp = await client.get(f"/items/{item_id}/drawer")
    assert drawer_resp.status_code == 200
    d_html = drawer_resp.text
    assert "cabinet-spotlight-card" in d_html
    assert f'data-spotlight-location-id="{drawer["id"]}"' in d_html
    assert f"locationSpotlight({drawer['id']})" in d_html
    assert "spotlight-backdrop-dim" in d_html
    assert 'x="220.0"' in d_html
    assert 'width="280.0"' in d_html
    assert f'hx-post="/hardware/locations/{drawer["id"]}/illuminate"' in d_html

    # 4. Unlink bbox & validate top-level bbox rejection + HTML grid generator form
    unlinked = await client.delete(f"/api/locations/{drawer['id']}/bbox")
    assert unlinked.status_code == 200
    assert unlinked.json()["location"]["visual_bbox"] is None

    bad_root_bbox = await client.put(
        f"/api/locations/{room_main['id']}/bbox",
        json={"x": 0.1, "y": 0.1, "w": 0.3, "h": 0.3},
    )
    assert bad_root_bbox.status_code == 400

    grid_form = await client.post(
        f"/locations/{cab_other['id']}/generate-grid",
        data={
            "rows": "2",
            "cols": "3",
            "naming_style": "grid",
            "prefix": "Schublade",
            "child_hierarchy_type": "drawer",
        },
        follow_redirects=False,
    )
    assert grid_form.status_code == 303
    assert "saved=grid&grid_created=6" in grid_form.headers["location"]


async def test_fullscreen_cabinet_editor_markup_and_batch_bbox_api(
    client: AsyncClient,
) -> None:
    room = (
        await client.post("/api/locations", json={"name": "Werkstatt Nord", "hierarchy_type": "room"})
    ).json()
    cabinet = (
        await client.post(
            "/api/locations",
            json={"name": "Raaco 36er Magazin", "parent_id": room["id"], "hierarchy_type": "cabinet"},
        )
    ).json()
    other_cabinet = (
        await client.post(
            "/api/locations",
            json={"name": "Fremdschrank", "parent_id": room["id"], "hierarchy_type": "cabinet"},
        )
    ).json()
    foreign_drawer = (
        await client.post(
            "/api/locations",
            json={"name": "Fremdfach", "parent_id": other_cabinet["id"], "hierarchy_type": "drawer"},
        )
    ).json()

    # Upload cabinet photo so visual_cabinet_stage renders preview + fullscreen editor
    photo_resp = await client.post(
        f"/locations/{cabinet['id']}/photo",
        files={"photo": ("raaco.jpg", _make_cabinet_jpeg(), "image/jpeg")},
        follow_redirects=False,
    )
    assert photo_resp.status_code == 303

    existing_keep = (
        await client.post(
            "/api/locations",
            json={
                "name": "Schublade Alt-1",
                "parent_id": cabinet["id"],
                "hierarchy_type": "drawer",
                "visual_bbox": {"x": 0.05, "y": 0.05, "w": 0.12, "h": 0.08},
            },
        )
    ).json()
    existing_unlink = (
        await client.post(
            "/api/locations",
            json={
                "name": "Schublade Alt-2",
                "parent_id": cabinet["id"],
                "hierarchy_type": "drawer",
                "visual_bbox": {"x": 0.2, "y": 0.05, "w": 0.12, "h": 0.08},
            },
        )
    ).json()

    # Verify HTML view includes calm preview + fullscreen overlay + tools + region-grid popover + sidebar
    view_resp = await client.get(f"/locations/{cabinet['id']}")
    assert view_resp.status_code == 200
    html = view_resp.text
    for marker in (
        'data-testid="cabinet-fullscreen-icon-btn"',
        'data-testid="cabinet-fullscreen-overlay"',
        'data-testid="cabinet-tool-select"',
        'data-testid="cabinet-tool-draw"',
        'data-testid="cabinet-tool-grid"',
        'data-testid="cabinet-region-grid-popover"',
        'data-testid="cabinet-batch-save-btn"',
        'data-testid="cabinet-batch-cancel-btn"',
        'data-testid="cabinet-sidebar-search"',
        "cabinet-micro-badge",
        "cabinet-floating-callout",
    ):
        assert marker in html

    # Batch-save: rename + move existing_keep, unlink existing_unlink via clear_unlisted,
    # and create a dense 6x6 (36 small drawers, including <1% height boxes) sub-region grid
    batch_items: list[dict[str, object]] = [
        {
            "child_id": existing_keep["id"],
            "name": "Schublade Top-Links",
            "hierarchy_type": "drawer",
            "visual_bbox": {"x": 0.02, "y": 0.02, "w": 0.18, "h": 0.06},
        }
    ]
    for r in range(6):
        for c in range(6):
            batch_items.append(
                {
                    "child_id": None,
                    "name": f"Block B R{r + 1}-C{c + 1}",
                    "hierarchy_type": "drawer",
                    "visual_bbox": {
                        "x": round(0.04 + c * 0.15, 4),
                        "y": round(0.20 + r * 0.009, 4),
                        "w": 0.13,
                        "h": 0.007,
                    },
                }
            )

    batch_resp = await client.put(
        f"/api/locations/{cabinet['id']}/bboxes/batch",
        json={"clear_unlisted": True, "items": batch_items},
    )
    assert batch_resp.status_code == 200
    bdata = batch_resp.json()
    assert bdata["ok"] is True
    assert bdata["created_count"] == 36
    assert bdata["updated_count"] == 1
    assert bdata["unlinked_count"] == 1
    assert len(bdata["children"]) == 38

    by_name = {ch["name"]: ch for ch in bdata["children"]}
    assert by_name["Schublade Top-Links"]["visual_bbox"] == {
        "x": 0.02,
        "y": 0.02,
        "w": 0.18,
        "h": 0.06,
    }
    # Unlisted child keeps its StorageLocation record & code, only its visual_bbox is cleared
    assert by_name["Schublade Alt-2"]["id"] == existing_unlink["id"]
    assert by_name["Schublade Alt-2"]["visual_bbox"] is None
    # Newly created dense sub-grid compartments receive BKR:LOC:<id> QR codes and sub-1% bboxes
    sample_new = by_name["Block B R6-C6"]
    assert sample_new["code"] == f"BKR:LOC:{sample_new['id']}"
    assert sample_new["visual_bbox"]["h"] == 0.007

    # Reject cross-container child_id tampering & duplicate child_id assignment
    bad_foreign = await client.put(
        f"/api/locations/{cabinet['id']}/bboxes/batch",
        json={
            "clear_unlisted": False,
            "items": [
                {
                    "child_id": foreign_drawer["id"],
                    "visual_bbox": {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
                }
            ],
        },
    )
    assert bad_foreign.status_code == 400

    bad_dup = await client.put(
        f"/api/locations/{cabinet['id']}/bboxes/batch",
        json={
            "clear_unlisted": False,
            "items": [
                {
                    "child_id": existing_keep["id"],
                    "visual_bbox": {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
                },
                {
                    "child_id": existing_keep["id"],
                    "visual_bbox": {"x": 0.4, "y": 0.4, "w": 0.2, "h": 0.2},
                },
            ],
        },
    )
    assert bad_dup.status_code == 400




async def test_arbitrary_depth_4plus_decoupled_types_custom_labels_and_undistorted_photo_layout(
    client: AsyncClient,
) -> None:
    # 4-level hierarchy: room -> cabinet -> drawer -> bin, plus compartment & custom_type_label
    room = (
        await client.post("/api/locations", json={"name": "Werkstatt EG", "hierarchy_type": "room"})
    ).json()
    cab = (
        await client.post(
            "/api/locations",
            json={"name": "IKEA Alex", "parent_id": room["id"], "hierarchy_type": "cabinet"},
        )
    ).json()
    drawer = (
        await client.post(
            "/api/locations",
            json={"name": "Schublade 3", "parent_id": cab["id"], "hierarchy_type": "drawer"},
        )
    ).json()
    gf_bin = (
        await client.post(
            "/api/locations",
            json={
                "name": "Widerstands-Bin",
                "parent_id": drawer["id"],
                "hierarchy_type": "bin",
                "custom_type_label": "Gridfinity 2×3",
                "visual_bbox": {"x": 0.1, "y": 0.1, "w": 0.35, "h": 0.4},
            },
        )
    ).json()
    comp = (
        await client.post(
            "/api/locations",
            json={
                "name": "Festfach Rechts",
                "parent_id": drawer["id"],
                "hierarchy_type": "compartment",
                "custom_type_label": "Festfach",
                "visual_bbox": {"x": 0.55, "y": 0.1, "w": 0.35, "h": 0.4},
            },
        )
    ).json()
    assert gf_bin["breadcrumb"] == "Werkstatt EG › IKEA Alex › Schublade 3 › Widerstands-Bin"
    assert comp["hierarchy_type"] == "compartment"
    assert comp["custom_type_label"] == "Festfach"

    # Also test room -> cabinet -> bin directly
    direct_bin = (
        await client.post(
            "/api/locations",
            json={"name": "Direkt-Bin", "parent_id": cab["id"], "hierarchy_type": "bin"},
        )
    ).json()
    assert direct_bin["breadcrumb"] == "Werkstatt EG › IKEA Alex › Direkt-Bin"

    # Upload a portrait photo (300x450) to level-3 drawer so level-3 visual_bbox & spotlight work
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (300, 450), color=(24, 48, 80)).save(buf, format="PNG")
    buf.seek(0)
    up_resp = await client.post(
        f"/locations/{drawer['id']}/update",
        data={
            "name": drawer["name"],
            "parent_id": str(cab["id"]),
            "hierarchy_type": "drawer",
            "custom_type_label": "",
        },
        files={"photo": ("drawer_portrait.png", buf.getvalue(), "image/png")},
        follow_redirects=False,
    )
    assert up_resp.status_code == 303

    # Level-3 drawer page must render visual-cabinet-stage with undistorted wrapper classes
    drawer_page = await client.get(f"/locations/{drawer['id']}")
    assert drawer_page.status_code == 200
    d_html = drawer_page.text
    assert 'data-testid="visual-cabinet-stage"' in d_html
    assert "location-photo-stage-wrap" in d_html
    assert "object-contain" in d_html
    assert "max-h-[420px]" in d_html
    assert "flex justify-center items-center" in d_html
    assert 'data-depth="3"' in d_html
    assert "Gridfinity 2×3" in d_html
    assert "Festfach" in d_html

    # Level-4 compartment page must render Position in <Drawer> spotlight with undistorted wrapper
    comp_page = await client.get(f"/locations/{comp['id']}")
    assert comp_page.status_code == 200
    c_html = comp_page.text
    assert "cabinet-spotlight-viewport" in c_html
    assert "location-photo-stage-wrap" in c_html
    assert "spotlight-svg-overlay" in c_html
    assert "object-contain" in c_html
    assert "max-h-[420px]" in c_html

    # Re-parenting across multiple levels: move gf_bin directly under cab, then back under drawer
    move_to_cab = await client.post(
        f"/locations/{gf_bin['id']}/reparent",
        data={"parent_id": str(cab["id"])},
        follow_redirects=False,
    )
    assert move_to_cab.status_code == 303
    locs_after = (await client.get("/api/locations")).json()
    by_id = {x["id"]: x for x in locs_after}
    assert by_id[gf_bin["id"]]["parent_id"] == cab["id"]
    assert by_id[gf_bin["id"]]["breadcrumb"] == "Werkstatt EG › IKEA Alex › Widerstands-Bin"
    assert by_id[gf_bin["id"]]["visual_bbox"] is None
