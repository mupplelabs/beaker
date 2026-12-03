from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService
from app.services.llm_service import TokenUsageMetrics, _provider_token_usage


def _make_png_bytes(width: int = 1200, height: int = 900) -> bytes:
    img = Image.new("RGB", (width, height), (28, 38, 52))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_issue19_test.db"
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


async def test_issue19_two_step_capture_and_single_item_inspector(client: AsyncClient) -> None:
    bin_resp = await client.post("/api/locations", json={"name": "IC Drawer 07"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    # ------------------------------------------------------------------
    # State 1: Calm centered input card (no review inspector clutter)
    # ------------------------------------------------------------------
    step1 = await client.get(f"/items/capture?location_id={bin_id}")
    assert step1.status_code == 200
    s1_html = step1.text
    assert 'class="capture-step1-card"' in s1_html
    assert 'id="capture-analyze-form"' in s1_html
    assert 'name="camera_image"' in s1_html
    assert 'name="upload_image"' in s1_html
    assert 'name="webcam_image_base64"' in s1_html
    assert 'name="prompt_text"' in s1_html
    assert 'name="storage_location_id"' in s1_html
    assert 'class="capture-review-workspace"' not in s1_html

    # ------------------------------------------------------------------
    # State 2: Full-width 45/55 Single-Item Inspector (input collapsed)
    # ------------------------------------------------------------------
    async def _fake_three_parts(*_args, **_kwargs):
        _provider_token_usage.set(
            TokenUsageMetrics(prompt_tokens=290, completion_tokens=120, total_tokens=410)
        )
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "NE555P Timer IC",
                    "description": "Precision bipolar timer",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 2,
                    "ymin": 0.10,
                    "xmin": 0.12,
                    "ymax": 0.35,
                    "xmax": 0.45,
                    "ocr_text": "NE555P",
                    "mpn": "NE555P",
                    "package": "DIP-8",
                    "confidence": 0.96,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LM358N Dual Op-Amp",
                    "description": "Low-power dual op-amp",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.42,
                    "xmin": 0.14,
                    "ymax": 0.66,
                    "xmax": 0.46,
                    "ocr_text": "LM358N",
                    "mpn": "LM358N",
                    "package": "DIP-8",
                    "confidence": 0.93,
                },
                {
                    "component_class": "capacitor",
                    "suggested_name": "100nF 50V Ceramic Capacitor",
                    "description": "Decoupling capacitor",
                    "category_path": ["Electronics", "Capacitors"],
                    "quantity": 10,
                    "ymin": 0.20,
                    "xmin": 0.58,
                    "ymax": 0.48,
                    "xmax": 0.86,
                    "value": "100nF",
                    "package": "0805",
                    "confidence": 0.91,
                },
            ]
        }

    png_bytes = _make_png_bytes()
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_three_parts,
    ):
        step2 = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": str(bin_id)},
            files={"upload_image": ("workbench_tray.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert step2.status_code == 200
    s2_html = step2.text

    # Input card is completely collapsed away in State 2; replaced by <- New Image / Back
    assert 'id="capture-analyze-form"' not in s2_html
    assert 'class="capture-step1-card"' not in s2_html
    assert 'class="capture-review-workspace"' in s2_html
    assert "New Image / Back" in s2_html
    assert 'hx-post="/items/capture/jobs/dismiss"' in s2_html

    # Left (~45%): Clickable bounding boxes + PartLens spotlight mask & crosshair + chips
    assert 'class="capture-visual-pane"' in s2_html
    assert 'x-data="bboxPhotoStage()"' in s2_html
    assert 'id="bbox-spotlight-mask-capture-review"' in s2_html
    assert 'fill="rgba(9, 13, 22, 0.62)"' in s2_html
    assert 'mask="url(#bbox-spotlight-mask-capture-review)"' in s2_html
    assert 'class="bbox-crosshair-line"' in s2_html
    assert '@mousemove="onStageMouseMove($event)"' in s2_html
    assert '@mouseleave="onStageMouseLeave()"' in s2_html
    assert "setHoveredBox(" in s2_html
    assert '@click="selectItem(0)"' in s2_html
    assert '@click="selectItem(1)"' in s2_html
    assert '@click="selectItem(2)"' in s2_html
    assert "selectAllBatch()" in s2_html
    assert "deselectAllBatch()" in s2_html

    # Right (~55%): Single-Item Inspector stepper, Ignore button, light footprint box & collapsed accordion
    assert 'class="capture-inspector-pane"' in s2_html
    assert "prevItem()" in s2_html
    assert "nextItem()" in s2_html
    assert "Part 1 of 3" in s2_html
    assert "Ignore Part" in s2_html
    assert 'class="footprint-light-box"' in s2_html
    assert '<details class="inspector-accordion">' in s2_html
    assert '<details class="inspector-accordion" open' not in s2_html

    # Sticky bottom bar with 1-line telemetry & primary "Import 3 Parts" CTA
    assert 'class="review-sticky-bar"' in s2_html
    assert "410 tok" in s2_html
    assert "Import 3 Parts" in s2_html

    # Verify German locale strings ("Neues Bild / Zurück", "Teil 1 von 3", "3 Teile übernehmen")
    client.cookies.set("beaker_locale", "de")
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_three_parts,
    ):
        step2_de = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": str(bin_id)},
            files={"upload_image": ("workbench_tray.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
    assert step2_de.status_code == 200
    assert "Neues Bild / Zurück" in step2_de.text
    assert "Teil 1 von 3" in step2_de.text
    assert "Teil ignorieren" in step2_de.text
    assert "3 Teile übernehmen" in step2_de.text

    # Clicking "<- Neues Bild / Zurück" swaps immediately back to State 1 centered card
    back_resp = await client.post(
        "/items/capture/jobs/dismiss",
        headers={"HX-Request": "true"},
    )
    assert back_resp.status_code == 200
    assert 'class="capture-step1-card"' in back_resp.text
    assert 'class="capture-review-workspace"' not in back_resp.text
