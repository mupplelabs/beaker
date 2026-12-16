from __future__ import annotations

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
