from __future__ import annotations

import html as html_lib
import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService, PartLensSyncService
from app.services.llm_service import TokenUsageMetrics, _provider_token_usage


def _make_Quadrant_png(width: int = 800, height: int = 600) -> bytes:
    """Create a deterministic quadrant-colored test image to verify crop coordinates."""
    img = Image.new("RGB", (width, height), (24, 34, 48))
    px = img.load()
    assert px is not None
    # Paint bottom-right corner bright emerald so min-size edge crops can be verified
    for y in range(int(height * 0.95), height):
        for x in range(int(width * 0.95), width):
            px[x, y] = (16, 185, 129)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_bbox_transform_test.db"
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
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


async def test_capture_inspector_renders_8_handles_pointer_events_and_reset_box(
    client: AsyncClient,
) -> None:
    async def _fake_detect(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "NE555P",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.20,
                    "xmin": 0.25,
                    "ymax": 0.45,
                    "xmax": 0.55,
                    "ocr_text": "NE555P",
                    "mpn": "NE555P",
                    "package": "DIP-8",
                    "confidence": 0.96,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_detect,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("board.png", _make_Quadrant_png(), "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html = resp.text

    # 1. All 8 handles (4 corners: nw, ne, sw, se + 4 edges: n, s, w, e) rendered on active box
    for handle_dir in ("nw", "ne", "sw", "se", "n", "s", "w", "e"):
        assert f'data-handle="{handle_dir}"' in html
        assert f"bbox-handle-{handle_dir}" in html
        assert f"onBoxHandlePointerDown($event, rb, '{handle_dir}')" in html

    assert 'class="bbox-transform-handles"' in html
    assert 'x-show="isTransformableBox(rb)"' in html
    assert "onBoxBodyPointerDown($event, rb)" in html
    assert "onBoxTransformPointerMove($event)" in html
    assert "onBoxTransformPointerUp($event)" in html

    # 2. Reset Box button in unified top image toolbar right cluster
    assert 'id="stage-reset-box-btn"' in html
    assert 'x-show="isActiveBoxModified() && !drawBoxMode"' in html
    assert '@click="resetActiveBox()"' in html
    assert "↺ Reset Box" in html

    # 3. Initial boxes carry original_bbox matching initial coordinates
    items_marker = 'data-inspector-items="'
    i_start = html.index(items_marker) + len(items_marker)
    i_end = html.index('"', i_start)
    parsed_items = json.loads(html_lib.unescape(html[i_start:i_end]))
    assert len(parsed_items) == 1
    box0 = parsed_items[0]["boxes"][0]
    assert box0["x"] == pytest.approx(0.25)
    assert box0["y"] == pytest.approx(0.20)
    assert box0["w"] == pytest.approx(0.30)
    assert box0["h"] == pytest.approx(0.25)
    assert box0["original_bbox"] == pytest.approx(
        {"x": 0.25, "y": 0.20, "w": 0.30, "h": 0.25}
    )


def test_bbox_transform_css_hitboxes_cursors_and_touch_action() -> None:
    css_path = Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "beaker.css"
    css = css_path.read_text(encoding="utf-8")

    # Active box enforces cursor: move and touch-action: none
    active_match = re.search(r"\.bbox-html-rect\.is-transform-active\s*\{([^}]*)\}", css, re.S)
    assert active_match is not None
    active_body = active_match.group(1)
    assert "cursor: move;" in active_body
    assert "touch-action: none;" in active_body

    # Handle hitbox >= 24x24 px with transparent invisible hit-area and touch-action: none
    handle_match = re.search(r"\.bbox-transform-handle\s*\{([^}]*)\}", css, re.S)
    assert handle_match is not None
    handle_body = handle_match.group(1)
    assert "touch-action: none;" in handle_body
    assert "background: transparent;" in handle_body
    w_match = re.search(r"width:\s*(\d+)px", handle_body)
    h_match = re.search(r"height:\s*(\d+)px", handle_body)
    assert w_match is not None and int(w_match.group(1)) >= 24
    assert h_match is not None and int(h_match.group(1)) >= 24

    # Directional resize cursors for all 8 handles
    expected_cursors = {
        "nw": "nwse-resize",
        "se": "nwse-resize",
        "ne": "nesw-resize",
        "sw": "nesw-resize",
        "n": "ns-resize",
        "s": "ns-resize",
        "e": "ew-resize",
        "w": "ew-resize",
    }
    for direction, cursor_val in expected_cursors.items():
        block = re.search(rf"\.bbox-handle-{direction}\s*\{{([^}}]*)\}}", css, re.S)
        assert block is not None, f"Missing .bbox-handle-{direction}"
        assert f"cursor: {cursor_val};" in block.group(1)


def test_beaker_js_box_move_resize_clamping_zoom_and_reset_logic() -> None:
    js_path = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "beaker.js"
    js_source = js_path.read_text(encoding="utf-8")

    for required_token in (
        "window.BEAKER_BBOX_MIN_SIZE = 0.015",
        "window.beakerComputeBoxTransform",
        "window.beakerPointerDeltaToNormalized",
        "setPointerCapture",
        "releasePointerCapture",
        "getBoundingClientRect",
        "original_bbox",
        "isActiveBoxModified",
        "resetActiveBox",
        "updateInspectorBoxRect",
    ):
        assert required_token in js_source

    osascript_bin = shutil.which("osascript")
    if not osascript_bin:
        return

    harness = f"""
var window = {{}};
var localStorageStore = {{}};
var localStorage = {{
  getItem: function(k) {{ return Object.prototype.hasOwnProperty.call(localStorageStore, k) ? localStorageStore[k] : null; }},
  setItem: function(k, v) {{ localStorageStore[k] = String(v); }},
  removeItem: function(k) {{ delete localStorageStore[k]; }}
}};
var navigator = {{}};
var CustomEvent = function(name, opts) {{ this.type = name; this.detail = (opts && opts.detail) || null; }};
var documentListeners = {{}};
var document = {{
  documentElement: {{ getAttribute: function() {{ return "dark"; }}, setAttribute: function() {{}} }},
  visibilityState: "visible",
  querySelector: function() {{ return null; }},
  addEventListener: function(ev, fn) {{ documentListeners[ev] = fn; }},
  removeEventListener: function() {{}}
}};
window.addEventListener = function() {{}};
window.removeEventListener = function() {{}};
window.dispatchEvent = function() {{}};
window.innerWidth = 1280;
window.devicePixelRatio = 1;
function queueMicrotask(fn) {{ fn(); }}
var registered = {{}};
var Alpine = {{
  data: function(name, factory) {{ registered[name] = factory; }}
}};

{js_source}

if (typeof documentListeners["alpine:init"] === "function") {{
  documentListeners["alpine:init"]();
}}

function assertClose(actual, expected, label) {{
  if (Math.abs(actual - expected) > 1e-4) {{
    throw new Error(label + ": expected " + expected + ", got " + actual);
  }}
}}

// 1. Zoomed & panned getBoundingClientRect delta math (400x300 @ 2.5x zoom = 1000x750 rect, pan -120,-80)
var zoomedRect = {{ left: -100, top: -50, width: 1000, height: 750 }};
var delta = window.beakerPointerDeltaToNormalized(200, 100, 300, 250, zoomedRect, zoomedRect);
assertClose(delta.dx, 0.10, "zoomed dx");
assertClose(delta.dy, 0.20, "zoomed dy");

// 2. Move within bounds & clamping against [0, 1] edges without shrinking box dimensions
var start = {{ x: 0.20, y: 0.30, w: 0.25, h: 0.20 }};
var moved = window.beakerComputeBoxTransform(start, "move", 0.15, -0.10);
assertClose(moved.x, 0.35, "move x");
assertClose(moved.y, 0.20, "move y");
assertClose(moved.w, 0.25, "move w");
assertClose(moved.h, 0.20, "move h");

var clampedMove = window.beakerComputeBoxTransform(start, "move", 0.95, -0.90);
assertClose(clampedMove.x, 0.75, "clamp right move x");
assertClose(clampedMove.y, 0.00, "clamp top move y");
assertClose(clampedMove.w, 0.25, "clamp move preserves w");
assertClose(clampedMove.h, 0.20, "clamp move preserves h");

// 3. All 8 resize handles: non-inversion, min-size 0.015, and [0, 1] clamping
var invNW = window.beakerComputeBoxTransform(start, "nw", 0.90, 0.90);
assertClose(invNW.x, 0.435, "nw min x anchored to x1 - 0.015");
assertClose(invNW.y, 0.485, "nw min y anchored to y1 - 0.015");
assertClose(invNW.w, 0.015, "nw min w");
assertClose(invNW.h, 0.015, "nw min h");

var invSE = window.beakerComputeBoxTransform(start, "se", -0.90, -0.90);
assertClose(invSE.x, 0.20, "se keeps x0 anchored");
assertClose(invSE.y, 0.30, "se keeps y0 anchored");
assertClose(invSE.w, 0.015, "se min w");
assertClose(invSE.h, 0.015, "se min h");

var clampNE = window.beakerComputeBoxTransform(start, "ne", 0.95, -0.95);
assertClose(clampNE.x, 0.20, "ne x0");
assertClose(clampNE.y, 0.00, "ne y0 clamped to 0");
assertClose(clampNE.w, 0.80, "ne w clamped to 1 - x0");
assertClose(clampNE.h, 0.50, "ne h clamped to y1");

var clampSW = window.beakerComputeBoxTransform(start, "sw", -0.95, 0.95);
assertClose(clampSW.x, 0.00, "sw x0 clamped to 0");
assertClose(clampSW.y, 0.30, "sw y0 anchored");
assertClose(clampSW.w, 0.45, "sw w to x1");
assertClose(clampSW.h, 0.70, "sw h clamped to 1 - y0");

var edgeN = window.beakerComputeBoxTransform(start, "n", 0.30, -0.05);
assertClose(edgeN.x, 0.20, "n ignores dx");
assertClose(edgeN.y, 0.25, "n shifts y");
assertClose(edgeN.w, 0.25, "n preserves w");
assertClose(edgeN.h, 0.25, "n grows h");

var edgeE = window.beakerComputeBoxTransform(start, "e", 0.10, 0.30);
assertClose(edgeE.w, 0.35, "e grows w");
assertClose(edgeE.h, 0.20, "e ignores dy");

var edgeS = window.beakerComputeBoxTransform(start, "s", 0.20, 0.12);
assertClose(edgeS.h, 0.32, "s grows h");
assertClose(edgeS.w, 0.25, "s ignores dx");

var edgeW = window.beakerComputeBoxTransform(start, "w", -0.08, 0.20);
assertClose(edgeW.x, 0.12, "w shifts x");
assertClose(edgeW.w, 0.33, "w grows w");
assertClose(edgeW.h, 0.20, "w ignores dy");

// 4. footprintPicker lifecycle: live loupe sync, bbox_json update, isActiveBoxModified & resetActiveBox
var fp = registered["footprintPicker"]("", "", 1);
var loupeRenders = 0;
fp.$nextTick = function(cb) {{ cb(); }};
fp.$refs = {{}};
fp.scheduleSaveState = function() {{}};
fp.renderMacroCrop = function() {{ loupeRenders += 1; }};
fp.stagedImageUrl = "/uploads/staging/test.jpg";
fp.items = [{{
  uid: "item-0",
  included: true,
  name: "TL072",
  boxes: [fp.normalizeInspectorBox({{ id: "box-0", x: 0.10, y: 0.20, w: 0.30, h: 0.25 }}, "box-0")]
}}];

if (fp.isActiveBoxModified() !== false) throw new Error("Initial box must not be marked modified");

fp.updateInspectorBoxRect(0, 0, {{ x: 0.18, y: 0.24, w: 0.36, h: 0.28 }}, false);
if (fp.isActiveBoxModified() !== true) throw new Error("Moved/resized box must mark isActiveBoxModified=true");
if (loupeRenders < 1) throw new Error("Move/resize must re-render Marking Loupe immediately");
if (fp.itemBboxJson(0) !== JSON.stringify([0.24, 0.18, 0.52, 0.54])) {{
  throw new Error("Unexpected bbox_json after transform: " + fp.itemBboxJson(0));
}}

fp.resetActiveBox();
if (fp.isActiveBoxModified() !== false) throw new Error("resetActiveBox must clear modified state");
if (fp.itemBboxJson(0) !== JSON.stringify([0.2, 0.1, 0.45, 0.4])) {{
  throw new Error("Unexpected bbox_json after reset: " + fp.itemBboxJson(0));
}}

// 5. Drawn box stores original_bbox and supports subsequent move + reset
fp.commitDrawnBox({{ x: 0.60, y: 0.62, w: 0.12, h: 0.14 }});
if (fp.currentIndex !== 1) throw new Error("commitDrawnBox should select drawn item");
if (fp.isActiveBoxModified() !== false) throw new Error("Freshly drawn box must not be modified");
fp.updateInspectorBoxRect(1, 0, {{ x: 0.65, y: 0.66, w: 0.15, h: 0.18 }}, false);
if (fp.isActiveBoxModified() !== true) throw new Error("Moved drawn box must show Reset Box");
fp.resetActiveBox();
assertClose(fp.items[1].boxes[0].x, 0.60, "drawn box reset x");
assertClose(fp.items[1].boxes[0].w, 0.12, "drawn box reset w");

"OK";
"""
    proc = subprocess.run(
        [osascript_bin, "-l", "JavaScript", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JS unit test failed: {proc.stderr or proc.stdout}"
    assert proc.stdout.strip() == "OK"


async def test_resized_min_box_crop_analyze_state_persistence_and_save(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_initial(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "resistor_smd",
                    "suggested_name": "SMD 0402 10k",
                    "category_path": ["Electronics", "Passives", "Resistors"],
                    "quantity": 1,
                    "ymin": 0.50,
                    "xmin": 0.50,
                    "ymax": 0.70,
                    "xmax": 0.70,
                    "ocr_text": "103",
                    "confidence": 0.91,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_initial,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("smd_edge.png", _make_Quadrant_png(1000, 800), "image/png")},
            headers={"HX-Request": "true"},
        )
    assert resp.status_code == 200
    html = resp.text

    staged_marker = 'name="staged_image_url" value="'
    s0 = html.index(staged_marker) + len(staged_marker)
    staged_url = html[s0 : html.index('"', s0)]

    job_marker = 'data-job-id="'
    j0 = html.index(job_marker) + len(job_marker)
    job_id = html[j0 : html.index('"', j0)]
    assert job_id

    # 1. Persist resized min-size (0.015 x 0.015) edge box while keeping original_bbox
    state_payload = {
        "jobId": job_id,
        "userId": "1",
        "updatedAt": 1765000000000,
        "currentIndex": 0,
        "stageViewMode": "overview",
        "drawBoxMode": False,
        "items": [
            {
                "uid": "item-0",
                "included": True,
                "name": "SMD 0402 10k",
                "quantity": 1,
                "categoryPath": "Electronics > Passives > Resistors",
                "boxes": [
                    {
                        "id": "box-0",
                        "x": 0.985,
                        "y": 0.985,
                        "w": 0.015,
                        "h": 0.015,
                        "original_bbox": {"x": 0.50, "y": 0.50, "w": 0.20, "h": 0.20},
                        "label": "SMD 0402 10k",
                        "ocr": "103",
                    }
                ],
            }
        ],
    }
    state_resp = await client.post(f"/items/capture/jobs/{job_id}/state", json=state_payload)
    assert state_resp.status_code == 200

    reload_resp = await client.get("/items/capture")
    assert reload_resp.status_code == 200
    saved_marker = 'data-saved-inspector-state="'
    sv0 = reload_resp.text.index(saved_marker) + len(saved_marker)
    restored_state = json.loads(
        html_lib.unescape(reload_resp.text[sv0 : reload_resp.text.index('"', sv0)])
    )
    restored_box = restored_state["items"][0]["boxes"][0]
    assert restored_box["x"] == pytest.approx(0.985)
    assert restored_box["w"] == pytest.approx(0.015)
    assert restored_box["original_bbox"] == pytest.approx(
        {"x": 0.50, "y": 0.50, "w": 0.20, "h": 0.20}
    )

    # 2. Crop analysis at minimum size (0.015 x 0.015) at bottom-right boundary succeeds
    seen_crop: dict[str, bytes | None] = {"bytes": None}

    async def _fake_crop_ai(*_args, **kwargs):
        seen_crop["bytes"] = kwargs.get("image_bytes")
        _provider_token_usage.set(
            TokenUsageMetrics(prompt_tokens=90, completion_tokens=40, total_tokens=130)
        )
        return {
            "ocr_text": "1002",
            "component_class": "resistor_smd",
            "suggested_name": "SMD 0402 10k 1%",
            "category_path": ["Electronics", "Passives", "Resistors"],
            "is_new_category": False,
            "attributes": {"value": "10k", "package": "0402", "footprint": "Resistor_SMD:R_0402_1005Metric"},
            "confidence": 0.97,
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_crop_ai,
    ):
        crop_resp = await client.post(
            "/items/capture/analyze-crop",
            json={
                "staged_image_url": staged_url,
                "x": 0.985,
                "y": 0.985,
                "w": 0.015,
                "h": 0.015,
                "padding": 0.14,
                "rotation_deg": 0,
                "prompt_hint": "",
            },
        )
    assert crop_resp.status_code == 200
    assert seen_crop["bytes"] is not None
    with Image.open(io.BytesIO(seen_crop["bytes"])) as cropped_img:
        r_val, g_val, b_val = cropped_img.getpixel((cropped_img.width // 2, cropped_img.height // 2))
        assert g_val > r_val and g_val > 120  # Confirms bottom-right emerald quadrant was cropped

    # 3. Saving item forwards updated moved/resized bbox_json
    monkeypatch.setenv("PARTLENS_ENABLED", "true")
    get_settings.cache_clear()
    exported_payloads: list[dict] = []

    async def _capture_export(*, item_id: int, image_url: str, payload: dict) -> None:
        exported_payloads.append(payload)

    with patch.object(PartLensSyncService, "export_verified_sample", side_effect=_capture_export):
        save_resp = await client.post(
            "/items/create",
            data={
                "name": "SMD 0402 10k 1%",
                "category_path_str": "Electronics > Passives > Resistors",
                "initial_quantity": "1",
                "min_quantity": "2",
                "unit": "pcs",
                "staged_image_url": staged_url,
                "ocr_text": "1002",
                "bbox_json": "[0.985, 0.985, 1.0, 1.0]",
                "contribute_to_partlens": "true",
            },
        )
    assert save_resp.status_code == 303
    assert len(exported_payloads) == 1
    assert exported_payloads[0]["bbox"] == pytest.approx([0.985, 0.985, 1.0, 1.0])
