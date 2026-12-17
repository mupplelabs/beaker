from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AuthService, InventoryService, LLMService


def _make_pcb_jpeg(width: int = 1200, height: int = 800) -> bytes:
    img = Image.new("RGB", (width, height), (11, 79, 138))
    draw = ImageDraw.Draw(img)
    draw.rectangle([120, 100, 1080, 700], outline=(56, 189, 248), width=4)
    draw.rectangle([300, 260, 520, 420], fill=(24, 24, 27), outline=(203, 213, 225), width=2)
    draw.ellipse([340, 290, 358, 308], fill=(251, 191, 36))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=92)
    return out.getvalue()


def _extract_bootstrap_json(html_text: str) -> dict[str, Any]:
    match = re.search(
        r'<script[^>]+id="pcb-inspector-bootstrap"[^>]*>\s*(\{.*?\})\s*</script>',
        html_text,
        re.DOTALL,
    )
    assert match is not None, "pcb-inspector-bootstrap JSON block missing"
    return json.loads(match.group(1))


@pytest.fixture()
async def pcb_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_pcb_studio_test.db"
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

    await dispose_engine()
    get_settings.cache_clear()


@pytest.mark.anyio
async def test_pcb_entry_has_no_redundant_buttons_or_presets(pcb_client: AsyncClient) -> None:
    resp = await pcb_client.get("/tools/pcb-inspector")
    assert resp.status_code == 200
    body = resp.text

    # Sleek single dropzone + Saved Boards + collapsed hint toggle present
    assert 'data-testid="pcb-entry-dropzone"' in body
    assert 'data-testid="pcb-saved-sessions-btn"' in body
    assert 'data-testid="pcb-toggle-hint-btn"' in body
    assert 'data-testid="pcb-new-board-btn"' in body

    # Single compact 44px (h-11) topbar + horizontally centered top progress HUD (matching /items/capture) + AbortController cancel
    assert 'class="pcb-studio-topbar h-11"' in body
    assert (
        'class="inspector-ai-progress-hud pcb-ai-progress-hud top-3 left-1/2 -translate-x-1/2 z-30 w-max max-w-[90%]"'
        in body
    )
    assert 'class="inspector-ai-hud-capsule"' in body
    assert 'class="inspector-ai-hud-bar pcb-ai-hud-bar"' in body
    assert 'data-testid="pcb-analysis-overlay"' in body
    assert 'data-testid="pcb-analysis-step-text"' in body
    assert 'data-testid="pcb-analysis-timer"' in body
    assert 'data-testid="pcb-cancel-analysis-btn"' in body
    assert "pcb-analysis-overlay-card" not in body
    assert "pcb-roi-scan-laser" not in body

    # Canvas viewport blur + zoom transition during isAnalyzing & initial right-panel skeleton state
    assert "is-analyzing-blur blur-[4px] scale-[1.01] pointer-events-none" in body
    assert 'class="photo-bbox-viewport transition-all duration-300"' in body
    assert 'data-testid="pcb-inspector-skeleton"' in body
    assert 'x-if="isAnalyzing && items.length === 0"' in body

    # Duplicate bottom ROI CTA & toolbar timer removed; pager & always-visible Analyze Zoom Region in canvas toolbar
    assert 'data-testid="pcb-status-analyze-region-btn"' not in body
    toolbar_block = body.split('<div\n          class="pcb-canvas-toolbar"', 1)[1].split('<div class="pcb-stage-frame">', 1)[0]
    assert 'data-testid="pcb-pager-prev"' in toolbar_block
    assert 'data-testid="pcb-pager-group-cycle"' in toolbar_block
    assert 'data-testid="pcb-pager-next"' in toolbar_block
    assert 'data-testid="pcb-analyze-region-btn"' in toolbar_block
    assert "isZoomedIn && stageViewMode" not in toolbar_block
    assert "analysisStepLabel" not in toolbar_block

    # Cancel button inside centered HUD remains active (never disabled during isAnalyzing)
    hud_block = body.split('id="pcb-ai-progress-hud"', 1)[1].split('<div class="inspector-photo-stage"', 1)[0]
    assert 'data-testid="pcb-cancel-analysis-btn"' in hud_block
    assert ":disabled=" not in hud_block

    bottom_dock_block = body.split('data-testid="pcb-silkscreen-strip"', 1)[1].split("</section>", 1)[0]
    assert 'data-testid="pcb-pager-prev"' not in bottom_dock_block
    assert "analyzeZoomRegion" not in bottom_dock_block

    # Quick Board Profiles & duplicate Capture/Upload bars removed from workspace DOM
    ws_html = body.split('data-testid="pcb-inspector-workspace"', 1)[1]
    assert "pcb-preset-bar" not in ws_html
    assert "usePreset(" not in ws_html
    assert "STM32 BluePill" not in ws_html
    assert "Pi Pico (RP2040)" not in ws_html

    boot = _extract_bootstrap_json(body)
    assert boot["initial_analysis"] is None


@pytest.mark.anyio
async def test_pcb_zoom_region_reanalysis_transforms_and_deduplicates_boxes(
    pcb_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "test-gemini-key")
    get_settings.cache_clear()

    call_idx = {"n": 0}

    async def _fake_llm(*_args, **_kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            # Initial full-board pass detects U1 and silkscreen GND
            return {
                "board_title": "Arduino UNO R3 Diagnostics",
                "board_revision": "Rev 3.0",
                "board_summary": "ATmega328P MCU board",
                "components": [
                    {
                        "ocr_text": "ATMEGA328P",
                        "designator": "U1",
                        "part_name": "ATmega328P-PU",
                        "mpn": "ATMEGA328P-PU",
                        "package": "DIP-28",
                        "value": None,
                        "role": "Main MCU",
                        "component_class": "ic",
                        "xmin": 0.30,
                        "ymin": 0.32,
                        "xmax": 0.44,
                        "ymax": 0.48,
                        "confidence": 0.97,
                    }
                ],
                "silkscreen_markers": [
                    {
                        "label": "GND",
                        "kind": "power",
                        "xmin": 0.26,
                        "ymin": 0.28,
                        "xmax": 0.30,
                        "ymax": 0.31,
                    }
                ],
            }
        # Second call: ROI crop at roi = {x: 0.20, y: 0.20, w: 0.40, h: 0.40}
        # U1 in ROI-local coords is [0.25..0.60, 0.30..0.70] -> maps to [0.30..0.44, 0.32..0.48] (duplicate!)
        # TP4 in ROI-local coords is [0.10..0.18, 0.50..0.58] -> maps to [0.24..0.272, 0.40..0.432] (new!)
        # C7 in ROI-local coords is [0.70..0.82, 0.20..0.30] -> maps to [0.48..0.528, 0.28..0.32] (new!)
        return {
            "board_title": "ROI Scan",
            "board_revision": None,
            "board_summary": "",
            "components": [
                {
                    "ocr_text": "ATMEGA328P",
                    "designator": "U1",
                    "part_name": "ATmega328P-PU",
                    "mpn": "ATMEGA328P-PU",
                    "package": "DIP-28",
                    "component_class": "ic",
                    "xmin": 0.25,
                    "ymin": 0.30,
                    "xmax": 0.60,
                    "ymax": 0.70,
                    "confidence": 0.96,
                },
                {
                    "ocr_text": "TP4",
                    "designator": "TP4",
                    "part_name": "3V3 Rail Testpad",
                    "mpn": None,
                    "package": "SMD-PAD",
                    "component_class": "test_point",
                    "xmin": 0.10,
                    "ymin": 0.50,
                    "xmax": 0.18,
                    "ymax": 0.58,
                    "confidence": 0.95,
                },
                {
                    "ocr_text": "104",
                    "designator": "C7",
                    "part_name": "100nF MLCC",
                    "mpn": "GRM155R71C104K",
                    "package": "0402",
                    "value": "100nF",
                    "component_class": "capacitor",
                    "xmin": 0.70,
                    "ymin": 0.20,
                    "xmax": 0.82,
                    "ymax": 0.30,
                    "confidence": 0.92,
                },
            ],
            "silkscreen_markers": [
                {
                    "label": "GND",
                    "kind": "power",
                    "xmin": 0.15,
                    "ymin": 0.20,
                    "xmax": 0.25,
                    "ymax": 0.275,
                },
                {
                    "label": "TP4_3V3",
                    "kind": "test_point",
                    "xmin": 0.08,
                    "ymin": 0.44,
                    "xmax": 0.20,
                    "ymax": 0.49,
                },
            ],
        }

    monkeypatch.setattr(LLMService, "call_structured_json", _fake_llm)

    jpg_bytes = _make_pcb_jpeg()
    init_resp = await pcb_client.post(
        "/api/pcb-inspector/analyze",
        files={"file": ("uno.jpg", jpg_bytes, "image/jpeg")},
    )
    assert init_resp.status_code == 200
    analysis = init_resp.json()["analysis"]
    analysis_id = analysis["id"]
    assert analysis_id is not None
    assert len(analysis["components"]) == 1

    roi_resp = await pcb_client.post(
        "/tools/pcb-inspector/analyze-region",
        json={
            "analysis_id": analysis_id,
            "image_path": analysis["image_path"],
            "roi": {"x": 0.20, "y": 0.20, "w": 0.40, "h": 0.40},
        },
    )
    assert roi_resp.status_code == 200
    roi_data = roi_resp.json()
    assert roi_data["ok"] is True

    # U1 and GND were deduplicated; TP4, C7, and TP4_3V3 were projected & appended
    assert len(roi_data["added_components"]) == 2
    assert len(roi_data["components"]) == 3
    assert len(roi_data["added_silkscreen_markers"]) == 1
    assert len(roi_data["silkscreen_markers"]) == 2

    tp4 = next(c for c in roi_data["components"] if c["designator"] == "TP4")
    assert tp4["box_kind"] == "test_point"
    assert tp4["bbox"]["xmin"] == pytest.approx(0.24, abs=0.002)
    assert tp4["bbox"]["ymin"] == pytest.approx(0.40, abs=0.002)
    assert tp4["bbox"]["xmax"] == pytest.approx(0.272, abs=0.002)
    assert tp4["bbox"]["ymax"] == pytest.approx(0.432, abs=0.002)


@pytest.mark.anyio
async def test_pcb_box_measurements_and_auto_resume_across_navigation(
    pcb_client: AsyncClient,
) -> None:
    # 1. Start PCB analysis -> automatically creates persisted draft session
    jpg_bytes = _make_pcb_jpeg()
    start_resp = await pcb_client.post(
        "/api/pcb-inspector/analyze",
        files={"file": ("power_board.jpg", jpg_bytes, "image/jpeg")},
        data={"board_query": "AMS1117-3.3 TP4 GND"},
    )
    assert start_resp.status_code == 200
    started = start_resp.json()["analysis"]
    aid = started["id"]
    assert isinstance(aid, int)

    # 2. Enrich box with structured diagnostic measurements & viewport zoom/pan state
    comps = started["components"]
    comps[0]["designator"] = "TP4"
    comps[0]["box_kind"] = "test_point"
    comps[0]["measured_voltage"] = "3.31 V"
    comps[0]["measured_resistance"] = "0.2 Ω"
    comps[0]["signal_note"] = "GND OK"
    comps[0]["status"] = "ok"
    comps[0]["notes"] = "Clean rail under 300mA load"

    put_resp = await pcb_client.put(
        f"/api/pcb-inspector/analyses/{aid}",
        json={
            "title": "Power Rail Board",
            "board_revision": "Rev B",
            "image_path": started["image_path"],
            "components": comps,
            "silkscreen_markers": started["silkscreen_markers"],
            "trace_overlays": [],
            "notes_md": "## Measurements\n- TP4 verified at 3.31 V",
            "viewport_state": {
                "zoomRatio": 3.25,
                "panRatioX": -0.18,
                "panRatioY": 0.12,
                "rotationDeg": 90,
                "highContrast": True,
                "selectedCompIdx": 0,
            },
        },
    )
    assert put_resp.status_code == 200
    saved_comp = put_resp.json()["analysis"]["components"][0]
    assert saved_comp["designator"] == "TP4"
    assert saved_comp["measured_voltage"] == "3.31 V"
    assert saved_comp["measured_resistance"] == "0.2 Ω"
    assert saved_comp["signal_note"] == "GND OK"
    assert saved_comp["status"] == "ok"

    # 3. Export CSV includes diagnostic measurement columns
    csv_resp = await pcb_client.get(f"/api/pcb-inspector/analyses/{aid}/export-csv")
    assert csv_resp.status_code == 200
    assert "Measured Voltage" in csv_resp.text
    assert "3.31 V" in csv_resp.text
    assert "0.2 Ω" in csv_resp.text
    assert "GND OK" in csv_resp.text

    # 4. Simulate leaving to /items and returning to /tools/pcb-inspector (no query params!)
    inv_resp = await pcb_client.get("/items")
    assert inv_resp.status_code == 200

    resume_resp = await pcb_client.get("/tools/pcb-inspector")
    assert resume_resp.status_code == 200
    boot = _extract_bootstrap_json(resume_resp.text)
    assert boot["initial_analysis"] is not None
    assert boot["initial_analysis"]["id"] == aid
    assert boot["initial_analysis"]["components"][0]["measured_voltage"] == "3.31 V"
    assert boot["initial_analysis"]["components"][0]["status"] == "ok"
    assert boot["initial_viewport_state"]["zoomRatio"] == 3.25
    assert boot["initial_viewport_state"]["rotationDeg"] == 90

    # 5. Clicking "<- New Board" dismisses active session while preserving board in Saved Boards
    dismiss_resp = await pcb_client.post("/api/pcb-inspector/session/dismiss")
    assert dismiss_resp.status_code == 200

    fresh_resp = await pcb_client.get("/tools/pcb-inspector")
    assert fresh_resp.status_code == 200
    fresh_boot = _extract_bootstrap_json(fresh_resp.text)
    assert fresh_boot["initial_analysis"] is None
    assert any(sa["id"] == aid for sa in fresh_boot["saved_analyses"])


@pytest.mark.anyio
async def test_pcb_roi_iou_045_dedup_and_concrete_designators_no_question_placeholders(
    pcb_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "test-gemini-key")
    get_settings.cache_clear()

    call_idx = {"n": 0}

    async def _fake_llm(*_args, **_kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return {
                "board_title": "USB Power Board",
                "board_revision": "Rev 1.2",
                "board_summary": "5V to 3.3V regulator stage",
                "components": [
                    {
                        "ocr_text": "1117-33",
                        "designator": "U1",
                        "part_name": "AMS1117-3.3",
                        "mpn": "AMS1117-3.3",
                        "package": "SOT-223",
                        "component_class": "ic",
                        "xmin": 0.20,
                        "ymin": 0.20,
                        "xmax": 0.40,
                        "ymax": 0.40,
                        "confidence": 0.96,
                    }
                ],
                "silkscreen_markers": [],
            }
        # ROI = full [0, 0, 1, 1] for exact IoU math:
        # 1) Candidate overlapping U1 [0.20..0.40, 0.20..0.40] with [0.20..0.34, 0.20..0.34]:
        #    inter = 0.14*0.14 = 0.0196, union = 0.04, IoU = 0.49 (> 0.45, < 0.50) -> MUST deduplicate!
        # 2) Generic placeholders F?, C?, TP? (GND), TP? (unmarked), D? (LED) -> MUST map to concrete names!
        return {
            "board_title": "ROI",
            "board_revision": None,
            "board_summary": "",
            "components": [
                {
                    "ocr_text": "",
                    "designator": "U?",
                    "part_name": "Regulator Body",
                    "component_class": "ic",
                    "xmin": 0.20,
                    "ymin": 0.20,
                    "xmax": 0.34,
                    "ymax": 0.34,
                    "confidence": 0.88,
                },
                {
                    "ocr_text": "500mA",
                    "designator": "F?",
                    "part_name": "Polyfuse F?",
                    "package": "1206",
                    "component_class": "other",
                    "xmin": 0.05,
                    "ymin": 0.10,
                    "xmax": 0.12,
                    "ymax": 0.16,
                    "confidence": 0.91,
                },
                {
                    "ocr_text": "",
                    "designator": "C?",
                    "part_name": "Unknown",
                    "package": "0603",
                    "value": "100nF",
                    "component_class": "capacitor",
                    "xmin": 0.46,
                    "ymin": 0.22,
                    "xmax": 0.52,
                    "ymax": 0.28,
                    "confidence": 0.90,
                },
                {
                    "ocr_text": "GND",
                    "designator": "TP?",
                    "part_name": "Pad?",
                    "package": "SMD-PAD",
                    "component_class": "test_point",
                    "xmin": 0.60,
                    "ymin": 0.30,
                    "xmax": 0.66,
                    "ymax": 0.36,
                    "confidence": 0.93,
                },
                {
                    "ocr_text": "",
                    "designator": "TP?",
                    "part_name": "Copper Test Point",
                    "package": "SMD-PAD",
                    "component_class": "test_point",
                    "xmin": 0.70,
                    "ymin": 0.30,
                    "xmax": 0.76,
                    "ymax": 0.36,
                    "confidence": 0.92,
                },
                {
                    "ocr_text": "",
                    "designator": "D?",
                    "part_name": "Green Power LED",
                    "package": "0603",
                    "component_class": "led",
                    "xmin": 0.80,
                    "ymin": 0.30,
                    "xmax": 0.86,
                    "ymax": 0.36,
                    "confidence": 0.94,
                },
            ],
            "silkscreen_markers": [],
        }

    monkeypatch.setattr(LLMService, "call_structured_json", _fake_llm)

    jpg_bytes = _make_pcb_jpeg()
    init_resp = await pcb_client.post(
        "/api/pcb-inspector/analyze",
        files={"file": ("usb_pwr.jpg", jpg_bytes, "image/jpeg")},
    )
    assert init_resp.status_code == 200
    analysis = init_resp.json()["analysis"]

    roi_resp = await pcb_client.post(
        "/tools/pcb-inspector/analyze-region",
        json={
            "analysis_id": analysis["id"],
            "image_path": analysis["image_path"],
            "roi": {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0},
        },
    )
    assert roi_resp.status_code == 200
    roi_data = roi_resp.json()

    # IoU 0.49 box against U1 deduplicated; 5 concrete new boxes added
    assert len(roi_data["added_components"]) == 5
    designators = [c["designator"] for c in roi_data["components"]]
    assert all("?" not in d for d in designators)
    assert "U1" in designators
    assert "PTC Fuse" in designators
    assert "SMD Cap" in designators
    assert "GND Pad" in designators
    assert "TP1" in designators
    assert "LED" in designators
    assert all("?" not in c["part_name"] for c in roi_data["components"])


@pytest.mark.anyio
async def test_pcb_new_board_concurrent_dismiss_and_viewport_sync_no_stale_data_error(
    pcb_client: AsyncClient,
) -> None:
    jpg_bytes = _make_pcb_jpeg()
    start_resp = await pcb_client.post(
        "/api/pcb-inspector/analyze",
        files={"file": ("race_board.jpg", jpg_bytes, "image/jpeg")},
        data={"board_query": "ESP32-DevKitC"},
    )
    assert start_resp.status_code == 200
    aid = start_resp.json()["analysis"]["id"]

    # Simulate concurrent in-flight viewport sync racing with "<- New Board" session dismiss
    results = await asyncio.gather(
        pcb_client.post(
            "/api/pcb-inspector/session/viewport",
            json={"analysis_id": aid, "viewport_state": {"zoomRatio": 1.8}},
        ),
        pcb_client.post("/api/pcb-inspector/session/dismiss"),
        pcb_client.post(
            "/api/pcb-inspector/session/viewport",
            json={"analysis_id": aid, "viewport_state": {"zoomRatio": 2.1}},
        ),
    )
    for res in results:
        assert res.status_code == 200

    # A late viewport sync arriving after dismiss must neither 500 nor resurrect the dismissed session
    late_vp = await pcb_client.post(
        "/api/pcb-inspector/session/viewport",
        json={"analysis_id": aid, "viewport_state": {"zoomRatio": 2.5}},
    )
    assert late_vp.status_code == 200

    fresh_resp = await pcb_client.get("/tools/pcb-inspector")
    assert fresh_resp.status_code == 200
    fresh_boot = _extract_bootstrap_json(fresh_resp.text)
    assert fresh_boot["initial_analysis"] is None

    # Direct interleaved two-session test reproducing the exact SQLAlchemy StaleDataError window
    from app.models import SystemSetting
    from app.services.pcb_inspector_service import PcbInspectorService

    sf = get_session_factory()
    async with sf() as s_init:
        await PcbInspectorService.set_active_session(s_init, 1, aid, {"zoomRatio": 1.0})

    async with sf() as s_vp, sf() as s_dismiss:
        # s_vp loads the ORM row into its identity map before s_dismiss deletes & commits it
        _loaded = await s_vp.get(SystemSetting, "pcb_inspector.active_session.1")
        assert _loaded is not None
        await PcbInspectorService.clear_active_session(s_dismiss, 1)
        await PcbInspectorService.set_active_session(
            s_vp,
            1,
            aid,
            viewport_state={"zoomRatio": 1.5},
            only_if_active=True,
        )


@pytest.mark.anyio
async def test_shared_studio_canvas_and_capture_aligned_pcb_detail_card(
    pcb_client: AsyncClient,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    studio_partial = repo_root / "app" / "templates" / "partials" / "_studio_canvas.html"
    studio_js = repo_root / "app" / "static" / "js" / "studio_canvas.js"
    assert studio_partial.exists()
    assert studio_js.exists()

    cap_tpl = (repo_root / "app" / "templates" / "partials" / "capture_review.html").read_text(encoding="utf-8")
    pcb_tpl = (repo_root / "app" / "templates" / "pcb_inspector.html").read_text(encoding="utf-8")
    assert '{% include "partials/_studio_canvas.html" %}' in cap_tpl
    assert '{% include "partials/_studio_canvas.html" %}' in pcb_tpl

    js_resp = await pcb_client.get("/static/js/studio_canvas.js")
    assert js_resp.status_code == 200
    assert "window.BeakerStudioCanvas" in js_resp.text

    page_resp = await pcb_client.get("/tools/pcb-inspector")
    assert page_resp.status_code == 200
    html = page_resp.text
    assert "/static/js/studio_canvas.js" in html
    assert 'data-stage-mode="pcb_inspector"' in html
    assert "inspector-header-crop-canvas" in html
    assert "ocr-token-pills" in html
    assert 'data-testid="pcb-footprint-card"' in html
    assert 'data-testid="pcb-box-diagnostics-card"' in html
