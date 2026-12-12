from __future__ import annotations

import html as html_lib
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AiUsageLog
from app.services import AiJobService, AuthService, ImageService, InventoryService
from app.services.llm_service import TokenUsageMetrics, _provider_token_usage


def _make_png_bytes(width: int, height: int) -> bytes:
    img = Image.new("RGB", (width, height), (32, 44, 62))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_issue21_test.db"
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


async def test_issue21_segmented_loupe_split_draw_box_and_analyze_crop(client: AsyncClient) -> None:
    # 1. Verify 4000x3000 source photo sends 1600x1200 to LLM while saving 3200x2400 local preview
    sent_to_llm: dict[str, bytes | None] = {"bytes": None}

    async def _fake_grouped_ics(*_args, **kwargs):
        sent_to_llm["bytes"] = kwargs.get("image_bytes")
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "TL072CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.18,
                    "xmin": 0.15,
                    "ymax": 0.34,
                    "xmax": 0.35,
                    "ocr_text": "TL072CP",
                    "mpn": "TL072CP",
                    "package": "DIP-8",
                    "confidence": 0.95,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LT1013CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.40,
                    "xmin": 0.15,
                    "ymax": 0.56,
                    "xmax": 0.37,
                    "ocr_text": "LT1013CP",
                    "mpn": "LT1013CP",
                    "package": "DIP-8",
                    "confidence": 0.94,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LT1013CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.53,
                    "xmin": 0.64,
                    "ymax": 0.68,
                    "xmax": 0.88,
                    "ocr_text": "LT1013CP",
                    "mpn": "LT1013CP",
                    "package": "DIP-8",
                    "confidence": 0.93,
                },
            ]
        }

    hi_res_png = _make_png_bytes(4000, 3000)
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_grouped_ics,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("esd_foam_ics.png", hi_res_png, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html = resp.text

    # LLM received max-1600px payload while staged file preserved 3200x2400
    llm_bytes = sent_to_llm["bytes"]
    assert isinstance(llm_bytes, bytes)
    with Image.open(io.BytesIO(llm_bytes)) as llm_img:
        assert llm_img.size == (1600, 1200)

    marker = 'name="staged_image_url" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    staged_url = html[start:end]
    staged_path = ImageService.resolve_upload_url(staged_url)
    assert staged_path is not None and staged_path.is_file()
    with Image.open(staged_path) as staged_img:
        assert staged_img.size == (3200, 2400)

    # 2. Verify Unified Top Studio Toolbar (View + Draw + Zoom + Box/AI Tools) + Unobstructed Photo Stage + Flush Object Strip:
    row1_idx = html.index('data-testid="visual-toolbar-row-1"')
    zoom_grp_idx = html.index('data-testid="visual-toolbar-zoom"')
    stage_idx = html.index('class="inspector-photo-stage"')
    pills_idx = html.index('data-testid="visual-selection-pills"')
    header_card_idx = html.index('data-testid="inspector-header-card"')
    assert row1_idx < zoom_grp_idx < stage_idx < pills_idx < header_card_idx

    assert 'class="visual-canvas-footer"' not in html
    assert 'data-testid="visual-canvas-footer"' not in html
    assert 'data-testid="visual-floating-zoom-pill"' not in html
    assert 'data-testid="visual-toolbar-row-2"' not in html
    assert 'class="draw-mode-banner"' not in html

    # Draw-mode status lives in the bottom status bar (.review-sticky-bar), not above the image
    sticky_bar_pos = html.index('class="review-sticky-bar"')
    draw_status_pos = html.index('data-testid="draw-mode-footer-status"')
    assert stage_idx < sticky_bar_pos < draw_status_pos

    row1_html = html[row1_idx:stage_idx]
    stage_html = html[stage_idx:pills_idx]
    pills_html = html[pills_idx:header_card_idx]

    # Single Unified Top Row assertions (1.75px SVG outline icons + general zoom controls + native title/aria-label)
    assert 'stroke-width="1.75"' in row1_html
    assert 'stroke="currentColor"' in row1_html
    assert 'id="stage-tab-overview"' in row1_html
    assert 'id="stage-tab-loupe"' in row1_html
    assert 'id="stage-draw-box-btn"' in row1_html
    assert "stepStageZoom(-1)" in row1_html
    assert "stageZoomLabel()" in row1_html
    assert "stepStageZoom(1)" in row1_html
    assert 'id="stage-zoom-fit-btn"' in row1_html
    assert "resetStageZoom()" in row1_html
    assert "rotateMacroCrop()" in row1_html
    assert "toggleMacroContrast()" in row1_html
    assert "stepMacroBox(-1)" in row1_html
    assert "activeBoxIndexLabel(currentIndex)" in row1_html
    assert "stepMacroBox(1)" in row1_html
    assert 'id="inspector-split-part-btn"' in row1_html
    assert 'id="stage-reset-box-btn"' in row1_html
    assert 'class="visual-toolbar-divider"' in row1_html
    assert 'id="inspector-delete-box-btn"' in row1_html

    tab_ov_pos = row1_html.index('id="stage-tab-overview"')
    tab_lp_pos = row1_html.index('id="stage-tab-loupe"')
    draw_pos = row1_html.index('id="stage-draw-box-btn"')
    zoom_fit_pos = row1_html.index('id="stage-zoom-fit-btn"')
    split_pos = row1_html.index('id="inspector-split-part-btn"')
    reset_pos = row1_html.index('id="stage-reset-box-btn"')
    delete_pos = row1_html.index('id="inspector-delete-box-btn"')
    divider_pos = row1_html.rindex('class="visual-toolbar-divider"', 0, delete_pos)
    assert tab_ov_pos < tab_lp_pos < draw_pos < zoom_fit_pos < split_pos < reset_pos < divider_pos < delete_pos

    # Pure SVG outline Delete Box button attributes (rightmost danger icon button)
    del_btn_end = row1_html.index("</button>", delete_pos)
    del_btn_markup = row1_html[delete_pos:del_btn_end]
    assert "btn-danger" in del_btn_markup
    assert 'aria-label="Delete Active Box (Del)"' in del_btn_markup
    assert 'title="Delete Active Box (Del)"' in del_btn_markup
    assert 'stroke-width="1.75"' in del_btn_markup
    assert ">Delete Active Box<" not in del_btn_markup

    # Unobstructed Photo Stage (no zoom controls inside stage_html) + Flush Selection Strip underneath
    assert "stepStageZoom(" not in stage_html
    assert "selectItem(0)" in pills_html
    assert "selectFullImageOverview()" in pills_html
    assert "Full Image" in pills_html
    assert 'class="visual-pill-dot"' in pills_html

    assert 'class="inspector-chip-strip"' not in html
    assert 'class="bbox-draw-surface"' in html
    assert "onDrawMouseDown($event)" in html
    assert "onDrawTouchStart($event)" in html
    assert html.count("splitActiveBox()") == 1
    assert 'class="bbox-zoom-toolbar"' not in html
    assert 'class="macro-loupe-footer"' not in html
    assert "inspector-box-assist-bar" not in html
    assert 'openBoxInLoupe(rb.itemIdx, rb.localIdx)' in html
    assert 'openBoxInLoupe(1, 1)' in html
    assert 'id="inspector-analyze-crop-btn"' in html
    assert "analyzeActiveCrop(currentIndex)" in html
    # Header-Card (crop preview + Identify Crop + Ignore Part) -> Fields -> Stepper & OBJECTS IN IMAGE -> Sticky Bar
    crop_canvas_idx = html.index('x-ref="headerCropCanvas"')
    crop_btn_idx = html.index('id="inspector-analyze-crop-btn"')
    ignore_btn_idx = html.index("toggleBatchItem(currentIndex)", crop_btn_idx)
    comp_name_idx = html.index('id="inspector-name-0"')
    nav_idx = html.index('data-testid="inspector-stepper-bar"')
    objects_idx = html.index('data-testid="inspector-objects-list"')
    full_img_obj_idx = html.index('data-testid="inspector-object-full-image"')
    sticky_idx = html.index('class="review-sticky-bar"')
    telemetry_idx = html.index('class="inspector-telemetry-line mono"')
    assert (
        header_card_idx
        < crop_canvas_idx
        < crop_btn_idx
        < ignore_btn_idx
        < comp_name_idx
        < nav_idx
        < objects_idx
        < full_img_obj_idx
        < sticky_idx
        < telemetry_idx
    )
    assert "Objects in Image" in html[objects_idx:sticky_idx]
    assert "Full Image" in html[objects_idx:sticky_idx]
    assert "1600×1200 px" in html[sticky_idx:]
    assert 'x-ref="macroCanvas"' in html
    assert "rotateMacroCrop()" in html
    assert "toggleMacroContrast()" in html
    assert 'inputmode="numeric"' in html
    assert 'inputmode="decimal"' not in html

    # 3. Verify per-item boxes[] state JSON (item #0 has 1 box -> qty 1; item #1 has 2 boxes -> qty 2)
    items_marker = 'data-inspector-items="'
    i_start = html.index(items_marker) + len(items_marker)
    i_end = html.index('"', i_start)
    parsed_items = json.loads(html_lib.unescape(html[i_start:i_end]))
    assert len(parsed_items) == 2
    assert len(parsed_items[0]["boxes"]) == 1
    assert parsed_items[0]["quantity"] == 1
    assert {"id", "x", "y", "w", "h"}.issubset(parsed_items[0]["boxes"][0].keys())
    assert len(parsed_items[1]["boxes"]) == 2
    assert parsed_items[1]["quantity"] == 2

    # 4. Verify POST /items/capture/analyze-crop crops region, pre-fills metadata & logs AiUsageLog
    crop_llm_seen: dict[str, bytes | None] = {"bytes": None}

    async def _fake_crop_llm(*_args, **kwargs):
        crop_llm_seen["bytes"] = kwargs.get("image_bytes")
        _provider_token_usage.set(
            TokenUsageMetrics(prompt_tokens=180, completion_tokens=65, total_tokens=245)
        )
        return {
            "suggested_name": "LM393P Dual Comparator",
            "description": "Low-offset dual differential comparator",
            "category_path": ["Electronics", "Integrated Circuits"],
            "suggested_unit": "pcs",
            "attributes": {
                "component_class": "ic",
                "mpn": "LM393P",
                "manufacturer": "Texas Instruments",
                "package": "DIP-8",
                "voltage": "2V to 36V",
            },
            "ocr_text": "TI LM393P",
            "confidence": 0.96,
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_crop_llm,
    ):
        crop_resp = await client.post(
            "/items/capture/analyze-crop",
            json={
                "staged_image_url": staged_url,
                "x": 0.20,
                "y": 0.25,
                "w": 0.25,
                "h": 0.15,
                "padding": 0.10,
                "rotation_deg": 90,
            },
        )

    assert crop_resp.status_code == 200
    crop_data = crop_resp.json()
    assert crop_data["ok"] is True
    assert crop_data["suggested_name"] == "LM393P Dual Comparator"
    assert crop_data["attributes"]["mpn"] == "LM393P"
    assert crop_data["attributes"]["package"] == "DIP-8"
    assert "Package_DIP:DIP-8" in crop_data["footprint_resolved"]["id"]
    assert crop_data["telemetry"]["total_tokens"] == 245

    # Rotation 90° swapped landscape crop (w > h) into portrait JPEG (h > w)
    crop_bytes = crop_llm_seen["bytes"]
    assert isinstance(crop_bytes, bytes)
    with Image.open(io.BytesIO(crop_bytes)) as crop_img:
        cw, ch = crop_img.size
        assert ch > cw

    # Path traversal rejected cleanly
    bad_resp = await client.post(
        "/items/capture/analyze-crop",
        json={"staged_image_url": "/uploads/../../etc/passwd", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
    )
    assert bad_resp.status_code == 404

    # Verify AiUsageLog recorded the crop inference tokens
    session_factory = get_session_factory()
    async with session_factory() as session:
        logs = (await session.execute(select(AiUsageLog).order_by(AiUsageLog.id.desc()))).scalars().all()
        assert any(row.total_tokens == 245 and row.prompt_tokens == 180 for row in logs)

    # 5. Verify German UI translations for Segmented-Switch, Split, Draw & Crop-AI
    client.cookies.set("beaker_locale", "de")
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_grouped_ics,
    ):
        resp_de = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("esd_foam_ics.png", hi_res_png, "image/png")},
            headers={"HX-Request": "true"},
        )
    assert resp_de.status_code == 200
    assert 'title="Gesamtansicht"' in resp_de.text
    assert 'title="Marking-Lupe (M)"' in resp_de.text
    assert 'title="Neue Box zeichnen (N)"' in resp_de.text
    assert 'title="90° drehen"' in resp_de.text
    assert 'title="Kontrast erhöhen"' in resp_de.text
    assert 'title="1 Teil aus Gruppe herauslösen"' in resp_de.text
    assert 'title="Box-Position zurücksetzen"' in resp_de.text
    assert 'title="Aktive Box löschen (Entf)"' in resp_de.text
    assert "Ausschnitt erkennen" in resp_de.text
    assert "Objekte im Bild" in resp_de.text
    assert "Gesamtbild" in resp_de.text


def test_inspector_light_theme_tokens_without_hardcoded_dark_wells() -> None:
    import re

    css_path = Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "beaker.css"
    css = css_path.read_text(encoding="utf-8")

    # Theme token --stage-well-bg and --emerald must be defined for both dark (:root) and light ([data-theme="light"])
    assert "--stage-well-bg:" in css
    assert "--emerald:" in css
    light_idx = css.index('[data-theme="light"]')
    light_block = css[light_idx : css.index("}", light_idx)]
    assert "--stage-well-bg:" in light_block
    assert "--emerald:" in light_block

    # Inspector containers must use theme variables rather than hardcoded dark hex/rgba backgrounds
    for selector in (
        r"\.inspector-photo-stage\s*\{([^}]*)\}",
        r"\.macro-crop-well\s*\{([^}]*)\}",
        r"\.bbox-zoom-toolbar\s*\{([^}]*)\}",
        r"\.visual-stage-header\s*\{([^}]*)\}",
    ):
        match = re.search(selector, css, re.S)
        assert match is not None, f"Missing CSS block for {selector}"
        body = match.group(1)
        assert "#090d16" not in body
        assert "#060911" not in body
        assert "rgba(15, 23, 42" not in body


def test_compact_two_row_toolbar_css_desktop_1440_and_mobile_375() -> None:
    import re

    css_path = Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "beaker.css"
    css = css_path.read_text(encoding="utf-8")

    # 1. .visual-stage-header stacks 2 calm rows; each .visual-toolbar-row prevents wrapping (flex-wrap: nowrap)
    header_match = re.search(r"\.visual-stage-header\s*\{([^}]*)\}", css, re.S)
    assert header_match is not None
    assert "flex-direction: column" in header_match.group(1)

    row_match = re.search(r"\.visual-toolbar-row\s*\{([^}]*)\}", css, re.S)
    assert row_match is not None
    assert "flex-wrap: nowrap" in row_match.group(1)

    # 2. Desktop (>= 768px, e.g. 1440x900) enforces >= 36x36 px minimum hit target on icon-only Delete Box button
    icon_btn_match = re.search(r"\.visual-icon-only-btn\s*\{([^}]*)\}", css, re.S)
    assert icon_btn_match is not None
    assert "min-block-size: 36px" in icon_btn_match.group(1)
    assert "min-inline-size: 36px" in icon_btn_match.group(1)

    # 3. Touch (pointer: coarse) and Mobile (< 768px, e.g. 375x812) enforce >= 44x44 px touch target on Delete Box
    coarse_idx = css.index("@media (pointer: coarse)")
    coarse_block = css[coarse_idx : coarse_idx + 320]
    assert "min-block-size: 44px" in coarse_block
    assert "min-inline-size: 44px" in coarse_block

    mobile_idx = css.index("@media (max-width: 767px)")
    mobile_block = css[mobile_idx:]
    mobile_icon_match = re.search(r"\.visual-icon-only-btn\s*\{([^}]*)\}", mobile_block, re.S)
    assert mobile_icon_match is not None
    assert "min-block-size: 44px" in mobile_icon_match.group(1)
    assert "min-inline-size: 44px" in mobile_icon_match.group(1)

    # 4. Verify 62% / 38% Split-Screen Grid & Layout width budget for Desktop (1440x900) and Mobile (375x812):
    grid_match = re.search(r"\.capture-inspector-grid\s*\{([^}]*)\}", css, re.S)
    assert grid_match is not None
    assert "minmax(0, 62fr) minmax(0, 38fr)" in grid_match.group(1)

    desktop_pane_inner_px = int((1440 - 240 - 48 - 14) * (62 / 100) - 24)
    desktop_row1_est_px = (74 + 2 + 104 + 6) + 6 + 84 + 6 + 150 + 38
    assert desktop_row1_est_px <= desktop_pane_inner_px

    mobile_pane_inner_px = 375 - (2 * 8) - (2 * 6)
    mobile_row1_est_px = (58 + 2 + 84 + 6) + 4 + 60 + 4 + 108 + 20
    mobile_footer_est_px = (25 + 36 + 25) + 4 + 28 + 8 + (54 + 4 + 44)
    assert mobile_row1_est_px <= mobile_pane_inner_px
    assert mobile_footer_est_px <= mobile_pane_inner_px


async def test_full_canvas_zoom_loupe_controls_box_pager_and_group_skip_dom_css(
    client: AsyncClient,
) -> None:
    import re

    async def _fake_single_arduino(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "module",
                    "suggested_name": "Arduino Uno R3",
                    "category_path": ["Electronics", "Development Boards"],
                    "quantity": 1,
                    "ymin": 0.08,
                    "xmin": 0.06,
                    "ymax": 0.92,
                    "xmax": 0.94,
                    "ocr_text": "ARDUINO UNO R3 ATMEGA328P",
                    "mpn": "A000066",
                    "package": "Module",
                    "confidence": 0.97,
                }
            ]
        }

    png_bytes = _make_png_bytes(3200, 2400)
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_single_arduino,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("arduino_uno_r3.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html = resp.text

    # 1. Zoom controls (- / 100% / + / Fit) live outside visual-overview-tools so they stay visible in Marking Loupe
    ov_tools_start = html.index('class="visual-overview-tools"')
    ov_tools_end = html.index('data-testid="visual-toolbar-zoom"')
    loupe_tools_start = html.index('class="visual-loupe-tools"')
    assert ov_tools_start < ov_tools_end < loupe_tools_start
    ov_tools_chunk = html[ov_tools_start:ov_tools_end]
    assert 'id="stage-draw-box-btn"' in ov_tools_chunk
    assert 'id="stage-zoom-fit-btn"' not in ov_tools_chunk

    # 2. Top Box-Pager (◀ 1/1 ▶) is always displayed when a component is active (even Y === 1), right beside Split
    pager_idx = html.index('data-testid="visual-box-pager"')
    split_idx = html.index('id="inspector-split-part-btn"')
    split_end = html.index("</button>", split_idx)
    pager_chunk = html[pager_idx:split_end]
    assert 'x-show="!fullImageSelected && totalItems > 0"' in pager_chunk
    assert "itemBoxCount(currentIndex) > 1" not in pager_chunk
    assert '>1/1</span>' in pager_chunk
    assert ':disabled="itemBoxCount(currentIndex) <= 1"' in pager_chunk
    assert ':disabled="itemBoxCount(currentIndex) <= 1 || !isIncluded(currentIndex)"' in pager_chunk

    # 3. Bottom Pill Bar has ◀ and ▶ Group-Skip buttons flanking the pills track
    pills_start = html.index('data-testid="visual-selection-pills"')
    pills_end = html.index('data-testid="inspector-header-card"')
    pills_section = html[pills_start:pills_end]
    prev_grp_pos = pills_section.index('id="visual-group-prev-btn"')
    track_pos = pills_section.index('class="visual-selection-pills-track"')
    first_pill_pos = pills_section.index("selectItem(0)")
    full_pill_pos = pills_section.index("selectFullImageOverview()")
    next_grp_pos = pills_section.index('id="visual-group-next-btn"')
    assert prev_grp_pos < track_pos < first_pill_pos < full_pill_pos < next_grp_pos

    # 4. CSS outer-only overflow-hidden canvas clipping & >= 36px Desktop / >= 44px Touch hit targets
    css_path = Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "beaker.css"
    css = css_path.read_text(encoding="utf-8")

    stage_css = re.search(r"\.inspector-photo-stage\s*\{([^}]*)\}", css, re.S)
    assert stage_css is not None
    assert "overflow: hidden" in stage_css.group(1)
    assert "padding: 0" in stage_css.group(1)

    vp_css = re.search(r"\.inspector-photo-stage\s+\.photo-bbox-viewport\s*\{([^}]*)\}", css, re.S)
    assert vp_css is not None
    assert "inline-size: 100%" in vp_css.group(1)
    assert "block-size: 100%" in vp_css.group(1)
    assert "overflow: hidden" in vp_css.group(1)

    skip_css = re.search(r"\.visual-group-skip-btn\s*\{([^}]*)\}", css, re.S)
    assert skip_css is not None
    assert "min-block-size: 36px" in skip_css.group(1)
    assert "min-inline-size: 36px" in skip_css.group(1)


def test_full_canvas_zoom_pan_loupe_arduino_scale_and_keyboard_nav_js() -> None:
    import shutil
    import subprocess

    osascript_bin = shutil.which("osascript")
    if not osascript_bin:
        return

    js_path = Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "beaker.js"
    js_source = js_path.read_text(encoding="utf-8")

    harness = f"""
var window = {{}};
var localStorageStore = {{}};
var localStorage = {{
  getItem: function(k) {{ return Object.prototype.hasOwnProperty.call(localStorageStore, k) ? localStorageStore[k] : null; }},
  setItem: function(k, v) {{ localStorageStore[k] = String(v); }},
  removeItem: function(k) {{ delete localStorageStore[k]; }}
}};
var navigator = {{}};
var dispatchedEvents = [];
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
window.dispatchEvent = function(ev) {{ dispatchedEvents.push(ev); }};
window.innerWidth = 1440;
window.devicePixelRatio = 2;
function setTimeout(fn) {{ return 1; }}
function clearTimeout() {{}}
function queueMicrotask(fn) {{ fn(); }}
var registered = {{}};
var Alpine = {{
  data: function(name, factory) {{ registered[name] = factory; }}
}};

{js_source}

if (typeof documentListeners["alpine:init"] === "function") {{
  documentListeners["alpine:init"]();
}}

// --- 1. Overview (bboxPhotoStage): Full-Canvas-Zoom + Background / Space / Middle-Mouse / Touch Panning ---
var stage = registered["bboxPhotoStage"]();
stage.inspectorMode = true;
stage.$refs = {{
  stageEl: {{ offsetWidth: 340, offsetHeight: 500, getBoundingClientRect: function() {{ return {{ left: 190, top: 10, width: 340 * stage.zoomScale, height: 500 * stage.zoomScale }}; }} }},
  viewportEl: {{
    clientWidth: 720,
    clientHeight: 520,
    offsetWidth: 720,
    offsetHeight: 520,
    getBoundingClientRect: function() {{ return {{ left: 0, top: 0, width: 720, height: 520 }}; }},
    setPointerCapture: function() {{}},
    releasePointerCapture: function() {{}}
  }}
}};

stage.stepZoom(1);
if (!(stage.zoomScale > 1.4)) throw new Error("Expected stepZoom(1) to zoom in, got " + stage.zoomScale);

// Background drag pans freely (including horizontal pan on narrow portrait image inside wide 720px canvas!)
stage.onPointerDown({{ pointerId: 1, pointerType: "mouse", button: 0, clientX: 300, clientY: 260, preventDefault: function() {{}} }});
stage.onPointerMove({{ pointerId: 1, pointerType: "mouse", clientX: 410, clientY: 195, preventDefault: function() {{}} }});
stage.onPointerUp({{ pointerId: 1, pointerType: "mouse" }});
if (!(stage.panX > 80 && stage.panY < -40)) {{
  throw new Error("Expected background drag to pan freely in X and Y, got panX=" + stage.panX + ", panY=" + stage.panY);
}}

// Middle-mouse drag (button === 1) pans even over an active box handle
var activeRb = {{ itemIdx: 0, localIdx: 0, flatIdx: 0, x: 0.1, y: 0.1, w: 0.5, h: 0.5 }};
stage.currentIndex = 0;
stage.isIncluded = function() {{ return true; }};
stage.activeBoxIndexFor = function() {{ return 0; }};
stage.onBoxHandlePointerDown({{ pointerId: 2, pointerType: "mouse", button: 1, clientX: 200, clientY: 200 }}, activeRb, "se");
if (stage.boxTransform !== null) throw new Error("Middle mouse on handle must not start box resize");
stage.onPointerDown({{ pointerId: 2, pointerType: "mouse", button: 1, clientX: 200, clientY: 200, preventDefault: function() {{}} }});
stage.onPointerMove({{ pointerId: 2, pointerType: "mouse", clientX: 150, clientY: 240, preventDefault: function() {{}} }});
stage.onPointerUp({{ pointerId: 2, pointerType: "mouse" }});

// Space + Drag pans even over active box body
stage.onStageKeydown({{ code: "Space", key: " ", target: {{ tagName: "DIV" }}, preventDefault: function() {{}} }});
if (!stage.spacePressed) throw new Error("Space keydown should set spacePressed=true");
stage.onBoxBodyPointerDown({{ pointerId: 3, pointerType: "mouse", button: 0, clientX: 250, clientY: 250, target: {{ closest: function() {{ return null; }} }} }}, activeRb);
if (stage.boxTransform !== null) throw new Error("Space+Drag on box body must pan, not move box");
stage.onStageKeyup({{ code: "Space", key: " " }});

// Touch-Drag when zoomed pans instead of moving active box
stage.onBoxBodyPointerDown({{ pointerId: 4, pointerType: "touch", button: 0, clientX: 250, clientY: 250, target: {{ closest: function() {{ return null; }} }} }}, activeRb);
if (stage.boxTransform !== null) throw new Error("Touch-Drag while zoomed must pan, not move active box");

// Fit resets zoom and pan (panX = 0, panY = 0)
stage.resetZoom();
if (stage.zoomScale !== 1 || stage.panX !== 0 || stage.panY !== 0) {{
  throw new Error("Fit (resetZoom) must reset zoomScale=1, panX=0, panY=0");
}}

// --- 2. Marking Loupe: Math.max(fitScale, cropFitScale) on > 70% Arduino Uno R3 (Desktop & Mobile, 0° & 90°) ---
var fp = registered["footprintPicker"]("", "", 2);
fp.$nextTick = function(cb) {{ cb(); }};
fp.scheduleSaveState = function() {{}};
fp.stagedImageUrl = "/uploads/staging/arduino.jpg";
fp.macroImageLoaded = true;
fp.macroSourceImg = {{ naturalWidth: 3200, naturalHeight: 2400, width: 3200, height: 2400 }};
var fakeCtx = {{
  save: function() {{}},
  restore: function() {{}},
  clearRect: function() {{}},
  translate: function() {{}},
  rotate: function() {{}},
  drawImage: function() {{}}
}};
var macroCanvasEl = {{ width: 0, height: 0, style: {{}}, getContext: function() {{ return fakeCtx; }} }};
var headerCanvasEl = {{ width: 0, height: 0, style: {{}}, getContext: function() {{ return fakeCtx; }} }};
var wellWidth = 720;
var wellHeight = 520;
fp.$refs = {{
  macroCanvas: macroCanvasEl,
  headerCropCanvas: headerCanvasEl,
  inspectorStageEl: {{ clientWidth: 720, clientHeight: 520 }},
  macroWell: {{
    get clientWidth() {{ return wellWidth; }},
    get clientHeight() {{ return wellHeight; }},
    getBoundingClientRect: function() {{ return {{ left: 0, top: 0, width: wellWidth, height: wellHeight }}; }},
    setPointerCapture: function() {{}},
    releasePointerCapture: function() {{}}
  }}
}};

// Item 0: Arduino Uno R3 covering 73.9% of image area (0.88 * 0.84 = 0.7392 > 0.70)
// Item 1: 3x 10k Resistors (multi-box Y=3)
fp.items = [
  {{
    uid: "item-arduino",
    included: true,
    name: "Arduino Uno R3",
    quantity: 1,
    boxes: [fp.normalizeInspectorBox({{ id: "b-ard", x: 0.06, y: 0.08, w: 0.88, h: 0.84 }}, "b-ard")]
  }},
  {{
    uid: "item-res",
    included: true,
    name: "10k Resistor",
    quantity: 3,
    boxes: [
      fp.normalizeInspectorBox({{ id: "b-r1", x: 0.12, y: 0.15, w: 0.08, h: 0.18 }}, "b-r1"),
      fp.normalizeInspectorBox({{ id: "b-r2", x: 0.28, y: 0.15, w: 0.08, h: 0.18 }}, "b-r2"),
      fp.normalizeInspectorBox({{ id: "b-r3", x: 0.44, y: 0.15, w: 0.08, h: 0.18 }}, "b-r3")
    ]
  }}
];
fp.batchTotal = 2;

// Check single-item Box-Pager label === "1/1"
if (fp.activeBoxIndexLabel(0) !== "1/1") {{
  throw new Error("Expected single-box pager label 1/1, got " + fp.activeBoxIndexLabel(0));
}}

// Switch to Marking Loupe on Desktop (1440x900 -> 720x520 canvas)
fp.setStageViewMode("loupe");
var mDesktop0 = fp.computeLoupeMetrics({{ iw: 3200, ih: 2400, stageW: 720, stageH: 520, box: fp.currentMacroBox(), rotationDeg: 0 }});
if (Math.abs(mDesktop0.initialScale - Math.max(mDesktop0.fitScale, mDesktop0.cropFitScale)) > 1e-6) {{
  throw new Error("initialScale must equal Math.max(fitScale, cropFitScale)");
}}
if (mDesktop0.initialScale < mDesktop0.fitScale) {{
  throw new Error("Arduino Loupe scale must never be smaller than Overview fitScale");
}}

// Rotate 90° (landscape Arduino becomes tall portrait: cropFitScale < fitScale, so initialScale clamps to fitScale!)
fp.rotateMacroCrop();
var mDesktop90 = fp.computeLoupeMetrics({{ iw: 3200, ih: 2400, stageW: 720, stageH: 520, box: fp.currentMacroBox(), rotationDeg: 90 }});
if (!(mDesktop90.cropFitScale < mDesktop90.fitScale && Math.abs(mDesktop90.initialScale - mDesktop90.fitScale) < 1e-6)) {{
  throw new Error("Rotated 90deg Arduino must clamp initialScale up to fitScale so it never shrinks");
}}

// Mobile (375x812 -> 359x292 canvas) check
wellWidth = 359;
wellHeight = 292;
var mMobile0 = fp.computeLoupeMetrics({{ iw: 3200, ih: 2400, stageW: 359, stageH: 292, box: fp.currentMacroBox(), rotationDeg: 0 }});
if (mMobile0.initialScale < mMobile0.fitScale) {{
  throw new Error("Mobile Arduino Loupe scale must never be smaller than Overview fitScale");
}}

// Loupe Zoom (+ / wheel) & Loupe Panning + Fit reset
wellWidth = 720;
wellHeight = 520;
fp.macroRotation = 0;
fp.renderMacroCrop();
fp.stepStageZoom(1);
if (!(fp.loupeZoomFactor > 1.4)) throw new Error("Zoom + must work inside Marking Loupe");
if (fp.loupeTransformStyle().indexOf("width: ") !== 0 || fp.loupeTransformStyle().indexOf("height: ") < 0) {{
  throw new Error("loupeTransformStyle() must preserve CSS width/height on reactive zoom, got: " + fp.loupeTransformStyle());
}}
fp.onLoupePointerDown({{ pointerId: 10, pointerType: "mouse", button: 0, clientX: 360, clientY: 260, preventDefault: function() {{}} }});
fp.onLoupePointerMove({{ pointerId: 10, pointerType: "mouse", clientX: 290, clientY: 315, preventDefault: function() {{}} }});
fp.onLoupePointerUp({{ pointerId: 10, pointerType: "mouse" }});
if (!(fp.loupePanX < -60 && fp.loupePanY > 45)) {{
  throw new Error("Loupe drag must pan loupePanX/loupePanY, got " + fp.loupePanX + "," + fp.loupePanY);
}}
fp.resetStageZoom();
if (fp.loupeZoomFactor !== 1 || fp.loupePanX !== 0 || fp.loupePanY !== 0) {{
  throw new Error("Fit in Marking Loupe must reset loupeZoomFactor=1 and pan=(0,0)");
}}
if (fp.loupeTransformStyle().indexOf("width: ") !== 0) {{
  throw new Error("loupeTransformStyle() must preserve CSS width/height after Fit reset");
}}

// --- 3. Two-Tier Navigation: ArrowRight / ArrowLeft + Box-Pager 1/3..3/3 + Input Guard + Loupe Auto-Center ---
fp.stepStageZoom(1);
fp.loupePanX = -55;
fp.loupePanY = 40;

// Typing ArrowRight inside <input>, <textarea>, or <select> must NOT switch groups
for (var tIdx = 0; tIdx < 3; tIdx++) {{
  var tagName = ["INPUT", "TEXTAREA", "SELECT"][tIdx];
  fp.onInspectorKeydown({{ key: "ArrowRight", target: {{ tagName: tagName }}, preventDefault: function() {{}} }});
  if (fp.currentIndex !== 0) throw new Error("ArrowRight inside " + tagName + " must not change group");
}}

// Pressing ArrowRight outside inputs switches group 0 -> 1 and auto-centers Loupe onto new box crop
var arrowPrevented = false;
fp.onInspectorKeydown({{ key: "ArrowRight", target: {{ tagName: "BODY" }}, preventDefault: function() {{ arrowPrevented = true; }} }});
if (!arrowPrevented || fp.currentIndex !== 1) throw new Error("ArrowRight must advance to group #2");
if (fp.loupeZoomFactor !== 1 || fp.loupePanX !== 0 || fp.loupePanY !== 0) {{
  throw new Error("Group switch in Marking Loupe must auto-center & reset crop fit");
}}
if (fp.activeBoxIndexLabel(1) !== "1/3") {{
  throw new Error("Expected group #2 box pager label 1/3, got " + fp.activeBoxIndexLabel(1));
}}

// Stepping top Box-Pager (◀ 1/3 ▶) updates box cursor and auto-centers Loupe onto the new box instance
fp.loupePanX = 33;
fp.stepMacroBox(1);
if (fp.activeBoxIndexLabel(1) !== "2/3" || fp.loupePanX !== 0) {{
  throw new Error("stepMacroBox(1) must advance to 2/3 and auto-center Loupe");
}}

// ArrowLeft returns to group #1
fp.onInspectorKeydown({{ key: "ArrowLeft", target: {{ tagName: "DIV" }}, preventDefault: function() {{}} }});
if (fp.currentIndex !== 0 || fp.activeBoxIndexLabel(0) !== "1/1") {{
  throw new Error("ArrowLeft must return to group #1 with 1/1 box pager");
}}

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


async def test_ai_provider_unavailable_clear_error_diagnostics_and_fallback_banner(
    client: AsyncClient,
) -> None:
    import httpx
    from app.services.llm_service import LLMProviderRequestError, describe_llm_provider_error

    # 1. Verify empty-string httpx.ConnectTimeout("") and HTTP errors never produce a dangling colon
    timeout_err = LLMProviderRequestError(
        provider="openai_compatible",
        endpoint="http://192.168.178.39:8000/v1",
        model="Qwen4-35B-A3B",
        cause=httpx.ConnectTimeout(""),
    )
    msg_de = describe_llm_provider_error(
        timeout_err,
        provider="openai_compatible",
        endpoint="http://192.168.178.39:8000/v1",
        model="Qwen4-35B-A3B",
        lang="de",
    )
    msg_en = describe_llm_provider_error(
        timeout_err,
        provider="openai_compatible",
        endpoint="http://192.168.178.39:8000/v1",
        model="Qwen4-35B-A3B",
        lang="en",
    )
    assert not msg_de.rstrip().endswith(":")
    assert not msg_en.rstrip().endswith(":")
    assert "http://192.168.178.39:8000/v1" in msg_de
    assert "Verbindungs-Timeout" in msg_de
    assert "connection timed out" in msg_en.lower()

    refused_de = describe_llm_provider_error(
        httpx.ConnectError(""),
        provider="openai_compatible",
        endpoint="http://192.168.178.39:8000/v1",
        lang="de",
    )
    assert "abgelehnt" in refused_de

    http_401_de = describe_llm_provider_error(
        LLMProviderRequestError(provider="gemini", status_code=401),
        provider="gemini",
        lang="de",
    )
    assert "HTTP 401" in http_401_de and "API-Key" in http_401_de

    # 2. Verify German Component Review Inspector renders visible amber banner + Retry AI + AI Settings
    client.cookies.set("beaker_locale", "de")
    png_bytes = _make_png_bytes(640, 480)
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=timeout_err,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("esp32_offline.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        admin_test = await client.post(
            "/admin/llm/test",
            data={
                "provider": "openai_compatible",
                "base_url": "http://192.168.178.39:8000/v1",
                "model": "Qwen4-35B-A3B",
                "api_key": "",
            },
        )

    assert resp.status_code == 200
    html_de = resp.text
    assert 'id="capture-ai-fallback-banner"' in html_de
    assert "KI-Anbieter nicht erreichbar — Offline-Entwurf aktiv" in html_de
    assert "Verbindungs-Timeout" in html_de
    assert 'id="fallback-retry-ai-btn"' in html_de
    assert "Erneut mit KI versuchen" in html_de
    assert "KI-Einstellungen" in html_de
    assert ": \n" not in html_de and '):">' not in html_de

    assert admin_test.status_code == 200
    assert "http://192.168.178.39:8000/v1" in admin_test.text
    assert "Verbindungs-Timeout" in admin_test.text


async def test_anytime_reanalyze_with_overwrite_confirm_dialog_and_model_override(
    client: AsyncClient,
) -> None:
    import asyncio

    # 1. Initial Vision-LLM run produces an unsatisfactory 1-box guess
    async def _initial_weak_model(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "Unknown IC",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.20,
                    "xmin": 0.25,
                    "ymax": 0.65,
                    "xmax": 0.75,
                    "ocr_text": "???",
                    "mpn": "",
                    "package": "SOIC-8",
                    "confidence": 0.61,
                }
            ]
        }

    client.cookies.set("beaker_locale", "de")
    png_bytes = _make_png_bytes(800, 600)
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_initial_weak_model,
    ):
        resp1 = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("soic8_chip.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp1.status_code == 200
    html1 = resp1.text
    # Re-analyze button + overwrite confirmation modal + provider/model picker are present even after full AI run
    assert 'id="stage-analyze-full-ai-btn"' in html1
    assert 'openReanalyzeConfirm()' in html1
    assert 'id="reanalyze-ai-confirm-dialog"' in html1
    assert "KI-Analyse erneut starten?" in html1
    assert "Vorhandene Bounding-Boxen (1)" in html1
    assert "Überschreiben &amp; neu analysieren" in html1 or "Überschreiben & neu analysieren" in html1
    assert 'id="reanalyze-provider-select"' in html1
    assert 'id="reanalyze-model-select"' in html1
    assert 'id="confirm-reanalyze-ai-btn"' in html1

    # Extract job_id & staged_image_url
    j_marker = 'data-job-id="'
    j_start = html1.index(j_marker) + len(j_marker)
    job1_id = html1[j_start : html1.index('"', j_start)]
    s_marker = 'data-staged-image="'
    s_start = html1.index(s_marker) + len(s_marker)
    staged_url = html1[s_start : html1.index('"', s_start)]

    # 2. Fetch selectable models via /items/capture/llm-models
    models_resp = await client.get("/items/capture/llm-models", params={"provider": "gemini"})
    assert models_resp.status_code == 200
    models_json = models_resp.json()
    assert models_json["ok"] is True
    assert models_json["provider"] == "gemini"
    assert len(models_json["models"]) >= 1

    # 3. User confirms overwrite and switches to another provider + model (`gemini` / `gemini-2.5-pro`)
    seen_override: dict[str, str | None] = {"model": None}

    async def _better_gemini_model(_sys: str, _usr: str, *, model: str | None = None, **_kw):
        seen_override["model"] = model
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "NE555DR Precision Timer",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.22,
                    "xmin": 0.26,
                    "ymax": 0.64,
                    "xmax": 0.74,
                    "ocr_text": "TI NE555DR",
                    "mpn": "NE555DR",
                    "package": "SOIC-8",
                    "confidence": 0.98,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_gemini",
        side_effect=_better_gemini_model,
    ):
        re_resp = await client.post(
            "/items/capture/jobs/reanalyze-ai",
            data={
                "job_id": job1_id,
                "staged_image_url": staged_url,
                "prompt_text": "TI SOIC-8 timer",
                "provider_override": "gemini",
                "model_override": "gemini-2.5-pro",
            },
            headers={"HX-Request": "true"},
        )
        assert re_resp.status_code == 200
        new_job_id = json.loads(re_resp.headers["HX-Trigger"])["beakerAiJobState"]["jobId"]

        for _ in range(40):
            j_obj = AiJobService.get_job(new_job_id)
            if j_obj is not None and j_obj.status == "completed":
                break
            await asyncio.sleep(0.05)

    assert seen_override["model"] == "gemini-2.5-pro"
    poll_resp = await client.get(
        f"/items/capture/jobs/{new_job_id}/poll",
        headers={"HX-Request": "true"},
    )
    assert poll_resp.status_code == 200
    assert "NE555DR Precision Timer" in poll_resp.text
    assert "gemini:gemini-2.5-pro" in poll_resp.text
    # And the user can STILL re-analyze again anytime afterwards
    assert 'id="stage-analyze-full-ai-btn"' in poll_resp.text


async def test_guru_meditation_error_banner_and_ignore_dismiss_with_statusbar_restore(
    client: AsyncClient,
) -> None:
    import httpx
    import re
    import shutil
    import subprocess

    # 1. CSS verification: #guru-meditation-bar (full-width, static flow, 4px solid #FF0000, border-radius: 0, #000000, 1.2s steps(1, end), prefers-reduced-motion, < 768px compact & 44x44 touch targets)
    css_path = Path(__file__).resolve().parents[1] / "app" / "static" / "css" / "beaker.css"
    css_text = css_path.read_text(encoding="utf-8")
    assert "@keyframes guru-blink" in css_text
    assert "#guru-meditation-bar" in css_text
    assert ".alert-guru-meditation" not in css_text
    guru_rule_slice = css_text[
        css_text.index("#guru-meditation-bar,\n.guru-meditation-bar") : css_text.index(
            ".guru-meditation-failure-line"
        )
    ]
    assert "position: static;" in guru_rule_slice
    assert "width: 100%;" in guru_rule_slice
    assert "background: #000000 !important;" in guru_rule_slice
    assert "border-width: 4px;" in guru_rule_slice
    assert "border-style: solid;" in guru_rule_slice
    assert "border-color: #FF0000;" in guru_rule_slice
    # Ensure !important is NEVER placed on border/border-color in the base #guru-meditation-bar rule
    assert "border:" not in guru_rule_slice
    assert "border-color: #FF0000 !important" not in guru_rule_slice
    assert "border-radius: 0 !important;" in guru_rule_slice
    assert "animation: guru-blink 1.2s steps(1, end) infinite;" in guru_rule_slice
    assert "var(--font-mono)" in guru_rule_slice

    assert "@media (prefers-reduced-motion: reduce)" in css_text
    reduced_slice = css_text[
        css_text.index("@media (prefers-reduced-motion: reduce)") : css_text.index(
            ".error-style-seg-form"
        )
    ]
    assert "animation: none !important;" in reduced_slice
    assert "border-color: #FF0000 !important;" in reduced_slice

    mobile_slice = css_text[
        css_text.index("/* Smartphone Viewports (< 768px):") :
    ]
    assert "border-width: 3px;" in mobile_slice
    assert "padding: 7px 10px;" in mobile_slice
    assert "font-size: 11px;" in mobile_slice
    assert "line-height: 1.35;" in mobile_slice
    assert ".guru-meditation-failure-sep" in mobile_slice
    mobile_btn_match = re.search(
        r"\.capture-fallback-action-btn\s*\{([^}]*)\}", mobile_slice, re.S
    )
    assert mobile_btn_match is not None
    assert "min-block-size: 44px;" in mobile_btn_match.group(1)
    assert "min-inline-size: 44px;" in mobile_btn_match.group(1)
    assert ".telemetry-fallback-label-mobile" in mobile_slice

    async def _fail_conn_refused(*_args, **_kwargs):
        raise httpx.ConnectError("All connection attempts failed")

    client.cookies.set("beaker_locale", "de")
    png_bytes = _make_png_bytes(640, 480)

    # 2. Toggle OFF mode: #guru-meditation-bar stays hidden; BEAKER banner renders alert-banner-amber + Ignorieren + clickable statusbar
    await client.post(
        "/admin/settings/appearance",
        data={"kiosk_default_theme": "dark", "guru_meditation_present": "1"},
        headers={"HX-Request": "true"},
    )
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fail_conn_refused,
    ):
        std_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "BC547B TO-92", "storage_location_id": ""},
            files={"upload_image": ("bc547_std.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        std_page = await client.get("/items/capture")

    assert std_resp.status_code == 200
    assert std_page.status_code == 200
    std_html = std_resp.text
    assert "alert-banner-amber" in std_html
    assert "alert-guru-meditation" not in std_html
    assert 'x-show="!errorBannerDismissed"' in std_html
    assert 'id="fallback-retry-ai-btn"' in std_html
    assert 'id="fallback-ai-settings-btn"' in std_html
    assert 'id="fallback-ignore-error-btn"' in std_html
    assert 'title="Erneut mit KI versuchen"' in std_html
    assert 'title="KI-Einstellungen"' in std_html
    assert 'title="Fehlerbanner ausblenden und im Offline-Entwurf weiterarbeiten"' in std_html
    assert "capture-fallback-banner-hint" not in std_html
    assert "Dein Foto bleibt erhalten." not in std_html
    assert ">Ignorieren<" not in std_html
    assert 'id="telemetry-restore-error-banner-btn"' in std_html
    assert "Offline-Heuristik · KI-Anbieter nicht erreichbar" in std_html
    assert '>KI offline<' in std_html
    assert '@click="restoreErrorBanner()"' in std_html
    # In standard mode, #guru-meditation-bar in base.html is hidden
    std_bar_idx = std_page.text.index('id="guru-meditation-bar"')
    std_bar_tag = std_page.text[std_bar_idx : std_page.text.index(">", std_bar_idx) + 1]
    assert "hidden" in std_bar_tag

    # 3. Guru Meditation mode: full-width #guru-meditation-bar above .app-topbar (no buttons, 2-line mono + fresh 8+8 UUID)
    #    AND regular BEAKER error banner with all 3 buttons preserved below!
    await client.post(
        "/admin/settings/appearance",
        data={"guru_meditation_present": "1", "guru_meditation_enabled": "true"},
        headers={"HX-Request": "true"},
    )
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fail_conn_refused,
    ):
        guru_resp_1 = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "BC547B TO-92", "storage_location_id": ""},
            files={"upload_image": ("bc547_guru1.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        guru_page_1 = await client.get("/items/capture")
        guru_resp_2 = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "BC547B TO-92", "storage_location_id": ""},
            files={"upload_image": ("bc547_guru2.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        guru_page_2 = await client.get("/items/capture")
        llm_test_guru = await client.post(
            "/admin/llm/test",
            data={
                "provider": "openai_compatible",
                "base_url": "http://127.0.0.1:9999/v1",
                "model": "qwen2.5-vl",
                "api_key": "",
            },
        )

    assert guru_resp_1.status_code == 200
    assert guru_resp_2.status_code == 200
    assert guru_page_1.status_code == 200
    assert guru_page_2.status_code == 200

    p1 = guru_page_1.text
    p2 = guru_page_2.text
    guru_bar_pos = p1.index('id="guru-meditation-bar"')
    topbar_pos = p1.index('<header class="app-topbar')
    beaker_banner_pos = p1.index('id="capture-ai-fallback-banner"')
    assert guru_bar_pos < topbar_pos < beaker_banner_pos, (
        "Expected #guru-meditation-bar directly above .app-topbar, pushing header and BEAKER alert banner down"
    )

    guru_bar_end = p1.index("</div>\n\n  <!-- ===", guru_bar_pos)
    guru_bar_html = p1[guru_bar_pos:guru_bar_end]
    guru_bar_open_tag = guru_bar_html[: guru_bar_html.index(">") + 1]
    assert "hidden" not in guru_bar_open_tag, "Expected #guru-meditation-bar visible when error + guru mode active"
    assert "<button" not in guru_bar_html
    assert "<a " not in guru_bar_html
    assert "Retry with AI" not in guru_bar_html
    assert "AI Settings" not in guru_bar_html
    assert "Ignore" not in guru_bar_html
    assert (
        'Software Failure.<span class="guru-meditation-failure-sep">   </span>Use the alert controls below to continue.'
        in guru_bar_html
    )

    m1 = re.search(r"Guru Meditation #([0-9A-F]{8}\.[0-9A-F]{8})", p1)
    m2 = re.search(r"Guru Meditation #([0-9A-F]{8}\.[0-9A-F]{8})", p2)
    assert m1 is not None, "Expected 8+8 uppercase hex Guru Meditation UUID on occurrence 1"
    assert m2 is not None, "Expected 8+8 uppercase hex Guru Meditation UUID on occurrence 2"
    assert m1.group(1) != m2.group(1), "Expected freshly generated random UUID on each error occurrence"

    # Regular BEAKER banner remains below in standard BEAKER design with compact 2-line text and 3 icon-only buttons
    assert 'class="alert-banner capture-fallback-banner alert-banner-amber"' in p1
    assert "alert-guru-meditation" not in p1
    assert 'title="Erneut mit KI versuchen"' in p1
    assert 'title="KI-Einstellungen"' in p1
    assert 'title="Fehlerbanner ausblenden und im Offline-Entwurf weiterarbeiten"' in p1
    assert "capture-fallback-banner-hint" not in p1
    assert "Offline-Heuristik · KI-Anbieter nicht erreichbar" in p1
    assert ">KI offline<" in p1

    # Each HTMX error partial carries a unique data-error-event-id and remains standard BEAKER alert-banner-amber
    ev1 = re.search(r'data-error-event-id="([0-9A-F]{8}\.[0-9A-F]{8})"', guru_resp_1.text)
    ev2 = re.search(r'data-error-event-id="([0-9A-F]{8}\.[0-9A-F]{8})"', guru_resp_2.text)
    assert ev1 is not None and ev2 is not None and ev1.group(1) != ev2.group(1)
    assert llm_test_guru.status_code == 200
    assert "alert-banner-amber" in llm_test_guru.text
    assert "alert-guru-meditation" not in llm_test_guru.text
    assert 'data-error-banner="llm-test-error"' in llm_test_guru.text

    # 4. Node JS unit check: crypto.randomUUID() refresh on every error event, Ignorieren sync with #guru-meditation-bar, and theme switch
    node_bin = shutil.which("node")
    if node_bin:
        js_script = """
        const fs = require("fs");
        const crypto = require("crypto");
        let registered = {};
        const codeNode = { textContent: "Guru Meditation #00000000.00000000" };
        const guruBarAttrs = { hidden: "hidden" };
        const guruBar = {
          hidden: true,
          getAttribute: (k) => (k in guruBarAttrs ? guruBarAttrs[k] : null),
          setAttribute: (k, v) => { guruBarAttrs[k] = String(v); },
          removeAttribute: (k) => { delete guruBarAttrs[k]; },
          querySelector: (sel) => sel === "[data-guru-code-line]" ? codeNode : null,
        };
        const bannerAttrs = {
          "data-error-banner": "capture-fallback",
          "data-error-event-id": "11111111.22222222",
          "data-error-dismissed": "false",
        };
        const bannerEl = {
          id: "capture-ai-fallback-banner",
          hidden: false,
          style: {},
          classes: new Set(["alert-banner", "alert-banner-amber"]),
          getAttribute: (k) => (k in bannerAttrs ? bannerAttrs[k] : null),
          setAttribute: (k, v) => { bannerAttrs[k] = String(v); },
          classList: {
            toggle(cls, force) {
              if (force) bannerEl.classes.add(cls);
              else bannerEl.classes.delete(cls);
            }
          }
        };
        const rootAttrs = { "data-error-style": "standard", "data-theme-mode": "light" };
        global.window = {
          crypto: { randomUUID: () => crypto.randomUUID() },
          BEAKER_I18N: {},
          BEAKER_DEFAULT_THEME: "light",
          BEAKER_ERROR_BANNER_STYLE: "standard",
          BEAKER_THEMES: {
            light: { id: "light", base: "light", builtin: true, error_style: "standard", branding: {} },
            "amiga-wb": { id: "amiga-wb", base: "dark", builtin: false, error_style: "guru", css_url: "/custom-themes/amiga-wb.css", branding: {} }
          },
          addEventListener() {},
          matchMedia: () => ({ matches: false, addEventListener() {} }),
        };
        global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
        global.CustomEvent = function(type, init) { this.type = type; this.detail = init && init.detail; };
        global.document = {
          documentElement: {
            getAttribute: (k) => rootAttrs[k] || null,
            setAttribute: (k, v) => { rootAttrs[k] = String(v); },
            removeAttribute: (k) => { delete rootAttrs[k]; },
          },
          head: { appendChild() {} },
          createElement: () => ({ setAttribute() {}, removeAttribute() {}, getAttribute: () => null }),
          querySelector: () => null,
          querySelectorAll: (sel) => sel === "[data-error-banner]" ? [bannerEl] : [],
          getElementById: (id) => {
            if (id === "guru-meditation-bar") return guruBar;
            if (id === "guru-meditation-code") return codeNode;
            if (id === "capture-ai-fallback-banner") return bannerEl;
            return null;
          },
          addEventListener: (ev, fn) => { if (ev === "alpine:init") global.__alpineInit = fn; },
          dispatchEvent() {},
        };
        global.Alpine = { data: (name, fn) => { registered[name] = fn; } };
        const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
        eval(code);
        global.__alpineInit();

        // Activate Guru toggle -> #guru-meditation-bar becomes visible with fresh crypto.randomUUID(), BEAKER banner stays amber
        window.updateBeakerThemeRegistry(null, null, "guru");
        if (rootAttrs["data-error-style"] !== "guru") throw new Error("Expected guru error style");
        if (guruBar.hidden !== false || ("hidden" in guruBarAttrs)) throw new Error("Expected #guru-meditation-bar visible");
        if (bannerEl.classes.has("alert-guru-meditation") || !bannerEl.classes.has("alert-banner-amber")) {
          throw new Error("Expected BEAKER inline banner to stay alert-banner-amber");
        }
        const firstGuruText = codeNode.textContent;
        if (!/^Guru Meditation #[0-9A-F]{8}\\.[0-9A-F]{8}$/.test(firstGuruText) || firstGuruText.endsWith("00000000.00000000")) {
          throw new Error("Expected fresh 8+8 hex UUID in #guru-meditation-bar: " + firstGuruText);
        }

        // Clicking Ignorieren hides BOTH inline BEAKER banner and top #guru-meditation-bar
        const fp = registered.footprintPicker("", "", 1);
        fp.scheduleSaveState = () => {};
        fp.dismissErrorBanner();
        if (fp.errorBannerDismissed !== true) throw new Error("Expected errorBannerDismissed=true");
        if (bannerAttrs["data-error-dismissed"] !== "true") throw new Error("Expected data-error-dismissed=true");
        if (guruBar.hidden !== true || !("hidden" in guruBarAttrs)) throw new Error("Expected #guru-meditation-bar hidden on Ignore");

        // Clicking statusbar warning restores BOTH inline BEAKER banner and top #guru-meditation-bar
        // even before Alpine asynchronously clears style.display = "none" from x-show
        bannerEl.style.display = "none";
        fp.restoreErrorBanner();
        if (fp.errorBannerDismissed !== false) throw new Error("Expected errorBannerDismissed=false");
        if (guruBar.hidden !== false || ("hidden" in guruBarAttrs)) throw new Error("Expected #guru-meditation-bar restored");
        bannerEl.style.display = "";

        // New error event (e.g. failed AI retry swap) rotates to a brand-new random UUID
        bannerAttrs["data-error-event-id"] = "33333333.44444444";
        window.syncGuruMeditationBar();
        const secondGuruText = codeNode.textContent;
        if (!/^Guru Meditation #[0-9A-F]{8}\\.[0-9A-F]{8}$/.test(secondGuruText) || secondGuruText === firstGuruText) {
          throw new Error("Expected distinct UUID on new error event: " + firstGuruText + " vs " + secondGuruText);
        }

        // Toggling Guru Meditation OFF hides #guru-meditation-bar while keeping BEAKER banner intact
        window.updateBeakerThemeRegistry(null, null, "standard");
        if (guruBar.hidden !== true) throw new Error("Expected #guru-meditation-bar hidden when toggle is off");
        console.log("GURU_JS_OK");
        """
        proc = subprocess.run([node_bin, "-e", js_script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"Node check failed: {proc.stderr or proc.stdout}"
        assert "GURU_JS_OK" in proc.stdout


def test_desktop_viewport_height_chain_and_horizontal_only_pill_scroll() -> None:
    import re
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    css = (repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")

    desktop_lock_idx = css.index("@media (min-width: 960px) and (min-height: 520px)")
    desktop_lock_block = css[desktop_lock_idx : desktop_lock_idx + 1800]

    assert ".app-main:has(.capture-review-workspace)" in desktop_lock_block
    assert "overflow-y: hidden;" in desktop_lock_block
    assert ".capture-stage-shell:has(.capture-review-workspace)" in desktop_lock_block
    assert "grid-template-rows: minmax(0, 1fr);" in desktop_lock_block
    assert "container-type: size;" in desktop_lock_block
    assert "max-block-size: calc(100cqh - 16px);" in desktop_lock_block

    sticky_match = re.search(
        r"\.capture-review-workspace\s+\.review-sticky-bar\s*\{([^}]*)\}",
        desktop_lock_block,
        re.S,
    )
    assert sticky_match is not None
    assert "position: relative" in sticky_match.group(1)
    assert "flex-shrink: 0" in sticky_match.group(1)

    osascript_bin = shutil.which("osascript")
    if not osascript_bin:
        return

    js_source = (repo_root / "app" / "static" / "js" / "beaker.js").read_text(encoding="utf-8")
    harness = f"""
var registered = {{}};
var setTimeout = function() {{ return 1; }};
var clearTimeout = function() {{}};
var mainContentEl = {{ scrollTop: 185, scrollLeft: 0 }};
var window = {{
  innerWidth: 1440,
  innerHeight: 820,
  BEAKER_BBOX_MIN_SIZE: 0.02,
  beakerClampNormalizedBox: function(r) {{ return r; }},
  beakerT: function(k) {{ return k; }},
  addEventListener: function() {{}},
  removeEventListener: function() {{}},
  dispatchEvent: function() {{}}
}};
var CustomEvent = function(name, opts) {{ this.type = name; this.detail = opts ? opts.detail : null; }};
var document = {{
  documentElement: {{ getAttribute: function() {{ return "light"; }}, setAttribute: function() {{}} }},
  addEventListener: function(ev, fn) {{ if (ev === "alpine:init") window.__init = fn; }},
  removeEventListener: function() {{}},
  getElementById: function(id) {{ return id === "main-content" ? mainContentEl : null; }},
  querySelector: function() {{ return null; }},
  querySelectorAll: function() {{ return []; }}
}};
var Alpine = {{ data: function(name, fn) {{ registered[name] = fn; }} }};
{js_source}
if (window.__init) window.__init();

var scrollIntoViewCalls = 0;
var pills = {{
  '[data-pill-index="0"]': {{
    getBoundingClientRect: function() {{ return {{ left: 10, right: 120, width: 110 }}; }},
    scrollIntoView: function() {{ scrollIntoViewCalls++; }}
  }},
  '[data-pill-index="1"]': {{
    getBoundingClientRect: function() {{ return {{ left: 340, right: 470, width: 130 }}; }},
    scrollIntoView: function() {{ scrollIntoViewCalls++; }}
  }},
  '.visual-selection-pill-full': {{
    getBoundingClientRect: function() {{ return {{ left: -40, right: 50, width: 90 }}; }},
    scrollIntoView: function() {{ scrollIntoViewCalls++; }}
  }}
}};
var trackEl = {{
  scrollLeft: 20,
  clientWidth: 300,
  getBoundingClientRect: function() {{ return {{ left: 0, right: 300, width: 300 }}; }},
  querySelector: function(sel) {{ return pills[sel] || null; }}
}};
var stageEl = {{ scrollTop: 64, scrollLeft: 12, clientWidth: 640, clientHeight: 420 }};
var wellEl = {{ scrollTop: 32, scrollLeft: 8, clientWidth: 640, clientHeight: 420 }};

var fp = registered.footprintPicker("", "", 2);
fp.items = [
  {{ uid: "u0", name: "R1", included: true, boxes: [{{ x: 0.1, y: 0.1, w: 0.2, h: 0.1 }}, {{ x: 0.1, y: 0.3, w: 0.2, h: 0.1 }}] }},
  {{ uid: "u1", name: "R2", included: true, boxes: [{{ x: 0.4, y: 0.4, w: 0.2, h: 0.1 }}] }}
];
fp.$refs = {{
  selectionPillsTrack: trackEl,
  inspectorStageEl: stageEl,
  macroWell: wellEl
}};
fp.$nextTick = function(cb) {{ cb(); }};
fp.renderMacroCrop = function() {{ fp.lockInspectorViewportScroll(); }};
fp.renderHeaderCrop = function() {{}};
fp.scheduleSaveState = function() {{}};
fp.isResistorItem = function() {{ return false; }};

fp.selectBoxOnStage(1, 0);
if (scrollIntoViewCalls !== 0) throw new Error("scrollIntoView must never be called");
if (trackEl.scrollLeft <= 20) throw new Error("Expected horizontal track.scrollLeft advance, got " + trackEl.scrollLeft);
if (mainContentEl.scrollTop !== 0) throw new Error("Expected #main-content scrollTop reset to 0, got " + mainContentEl.scrollTop);
if (stageEl.scrollTop !== 0 || wellEl.scrollTop !== 0) throw new Error("Expected stage/well scrollTop locked at 0");

fp.selectFullImageOverview();
if (scrollIntoViewCalls !== 0) throw new Error("scrollIntoView must never be called on full image");
if (trackEl.scrollLeft >= 190) throw new Error("Expected horizontal track.scrollLeft to scroll left for full image pill, got " + trackEl.scrollLeft);

var vpEl = {{ scrollTop: 48, scrollLeft: 19, clientWidth: 640, clientHeight: 420 }};
var bs = registered.bboxPhotoStage();
bs.inspectorMode = true;
bs.$refs = {{
  viewportEl: vpEl,
  stageEl: {{ offsetWidth: 600, offsetHeight: 400 }}
}};
bs.onStageViewportChange = function() {{}};
bs.stepZoom(1);
if (vpEl.scrollTop !== 0 || vpEl.scrollLeft !== 0) throw new Error("Expected viewportEl scrollTop/scrollLeft locked at 0 on zoom");
"VIEWPORT_LOCK_OK";
"""
    proc = subprocess.run(
        [osascript_bin, "-l", "JavaScript", "-e", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JXA check failed: {proc.stderr or proc.stdout}"
    assert "VIEWPORT_LOCK_OK" in proc.stdout







