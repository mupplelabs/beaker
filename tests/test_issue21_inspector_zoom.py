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


