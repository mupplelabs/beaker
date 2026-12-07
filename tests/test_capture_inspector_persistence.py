from __future__ import annotations

import html
import io
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService
from app.services.llm_service import TokenUsageMetrics


def _make_png_bytes(width: int = 800, height: int = 600) -> bytes:
    img = Image.new("RGB", (width, height), (24, 34, 48))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_inspector_persist_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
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


async def test_inspector_preserves_view_and_edits_across_navigation_and_reload(
    client: AsyncClient,
) -> None:
    initial_bin = await client.post("/api/locations", json={"name": "Tray A1"})
    assert initial_bin.status_code == 201
    bin_a_id = initial_bin.json()["id"]

    async def _fake_llm(*_args, **_kwargs):
        payload = {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "NE555 Timer",
                    "description": "Precision timer IC",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "is_new_category": False,
                    "suggested_unit": "pcs",
                    "detected_quantity": 2,
                    "mpn": "NE555P",
                    "manufacturer": "TI",
                    "value": "",
                    "package": "DIP-8",
                    "footprint": "Package_DIP:DIP-8_W7.62mm",
                    "voltage": "16V",
                    "datasheet_url": "",
                    "ocr_text": "NE555P",
                    "confidence": 0.94,
                    "boxes": [
                        {"ymin": 0.12, "xmin": 0.10, "ymax": 0.36, "xmax": 0.34, "ocr_text": "NE555P"},
                        {"ymin": 0.14, "xmin": 0.42, "ymax": 0.38, "xmax": 0.66, "ocr_text": "NE555P"},
                    ],
                }
            ]
        }
        return json.dumps(payload), TokenUsageMetrics(210, 95, 305)

    png_bytes = _make_png_bytes()
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_llm,
    ):
        start_resp = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "Timer tray", "storage_location_id": str(bin_a_id)},
            files={"upload_image": ("tray.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )
        assert start_resp.status_code == 200
        running_job = AiJobService.get_running_job_for_user(1)
        if running_job and running_job.task:
            await running_job.task

    # Retrieve latest job via poll endpoint and verify data-job-id is rendered
    job = AiJobService.get_active_or_unconsumed_job_for_user(1)
    assert job is not None
    job_id = job.job_id

    poll_resp = await client.get(f"/items/capture/jobs/{job_id}/poll")
    assert poll_resp.status_code == 200
    assert f'data-job-id="{job_id}"' in poll_resp.text

    # Simulate user performing automated (crop-AI) + manual edits + drawing box #2 + switching to Loupe rotated 90 deg
    inspector_snapshot = {
        "jobId": job_id,
        "userId": "1",
        "updatedAt": 1796500000123,
        "currentIndex": 1,
        "stageViewMode": "loupe",
        "drawBoxMode": False,
        "macroRotation": 90,
        "macroHighContrast": True,
        "boxCursorByUid": {"item-0": 1, "manual-1": 0},
        "uidSeq": 1,
        "contributeToPartlens": True,
        "inspectorScrollTop": 140,
        "stageViewport": {
            "zoomScale": 2.75,
            "panRatioX": -0.42,
            "panRatioY": -0.31,
            "focusedBoxIdx": 0,
            "groupCursorMap": {"1": 1},
        },
        "items": [
            {
                "uid": "item-0",
                "included": True,
                "isManualBox": False,
                "isSplitChild": False,
                "cropError": "",
                "cropTelemetry": "✨ 180 tok · 420 ms",
                "accordionOpen": True,
                "name": "NE555DR Precision Timer (Edited)",
                "mpn": "NE555DR",
                "quantity": 5,
                "categoryPath": "Electronics > Integrated Circuits",
                "isNewCategory": False,
                "approveNewCategory": True,
                "storageLocationId": str(bin_a_id),
                "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                "imageUrl": "",
                "library": "Package_SO",
                "description": "Manually refined description",
                "value": "",
                "package": "SOIC-8",
                "manufacturer": "Texas Instruments",
                "voltage": "16V",
                "minQuantity": 4,
                "unit": "pcs",
                "datasheetUrl": "https://example.com/ne555dr.pdf",
                "componentClass": "ic",
                "ocrText": "NE555DR",
                "boxes": [
                    {"id": "box-0", "x": 0.10, "y": 0.12, "w": 0.24, "h": 0.24, "label": "NE555", "ocr": "NE555DR"},
                    {"id": "box-1", "x": 0.42, "y": 0.14, "w": 0.24, "h": 0.24, "label": "NE555", "ocr": "NE555P"},
                ],
            },
            {
                "uid": "manual-1",
                "included": True,
                "isManualBox": True,
                "isSplitChild": False,
                "cropError": "",
                "cropTelemetry": "✨ 155 tok · 390 ms",
                "accordionOpen": True,
                "name": "100nF X7R Decoupling Cap",
                "mpn": "CL21B104KBCNNNC",
                "quantity": 10,
                "categoryPath": "Electronics > Passives > Capacitors",
                "isNewCategory": True,
                "approveNewCategory": True,
                "storageLocationId": "",
                "footprint": "Capacitor_SMD:C_0805_2012Metric",
                "imageUrl": "",
                "library": "Capacitor_SMD",
                "description": "Added via manual box + crop AI",
                "value": "100nF",
                "package": "0805",
                "manufacturer": "Samsung",
                "voltage": "50V",
                "minQuantity": 20,
                "unit": "pcs",
                "datasheetUrl": "",
                "componentClass": "capacitor",
                "ocrText": "",
                "boxes": [
                    {"id": "box-manual-1", "x": 0.72, "y": 0.55, "w": 0.14, "h": 0.12, "label": "", "ocr": ""},
                ],
            },
        ],
    }

    save_state_resp = await client.post(
        f"/items/capture/jobs/{job_id}/state",
        content=json.dumps(inspector_snapshot).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    assert save_state_resp.status_code == 200
    assert save_state_resp.json()["ok"] is True

    # Leave the Component Review Inspector to check /admin configuration and create a new bin
    admin_page = await client.get("/admin")
    assert admin_page.status_code == 200
    assert 'id="review-resume-global-bar"' in admin_page.text
    assert "2 Bauteil(e) offen" in admin_page.text
    assert 'href="/items/capture"' in admin_page.text

    new_bin_resp = await client.post("/api/locations", json={"name": "SMD Drawer B4"})
    assert new_bin_resp.status_code == 201
    bin_b_id = new_bin_resp.json()["id"]

    # Simulate process reload (clearing in-memory jobs) while user was inspecting config
    await AiJobService.clear_all_jobs()
    assert AiJobService.get_job(job_id) is None

    # Navigate back to /items/capture -> session + all automated & manual edits + view state restored from DB
    resumed = await client.get("/items/capture")
    assert resumed.status_code == 200
    html_text = resumed.text
    assert 'class="capture-review-workspace"' in html_text
    assert f'data-job-id="{job_id}"' in html_text
    assert f'<option value="{bin_b_id}"' in html_text  # Newly created bin is immediately selectable!

    match = re.search(r'data-saved-inspector-state="([^"]+)"', html_text)
    assert match is not None
    restored_state = json.loads(html.unescape(match.group(1)))
    assert restored_state["currentIndex"] == 1
    assert restored_state["stageViewMode"] == "loupe"
    assert restored_state["macroRotation"] == 90
    assert restored_state["macroHighContrast"] is True
    assert restored_state["stageViewport"]["zoomScale"] == 2.75
    assert len(restored_state["items"]) == 2
    assert restored_state["items"][0]["name"] == "NE555DR Precision Timer (Edited)"
    assert restored_state["items"][0]["cropTelemetry"] == "✨ 180 tok · 420 ms"
    assert restored_state["items"][1]["name"] == "100nF X7R Decoupling Cap"
    assert restored_state["items"][1]["isManualBox"] is True
    assert restored_state["items"][1]["value"] == "100nF"

    # Saving the batch consumes the review session so it no longer re-opens afterwards
    save_batch = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": job.staged_image_url or "",
            "item_count": "2",
            "include__0": "true",
            "name__0": "NE555DR Precision Timer (Edited)",
            "initial_quantity__0": "5",
            "category_path_str__0": "Electronics > Integrated Circuits",
            "storage_location_id__0": str(bin_a_id),
            "include__1": "true",
            "name__1": "100nF X7R Decoupling Cap",
            "initial_quantity__1": "10",
            "category_path_str__1": "Electronics > Passives > Capacitors",
            "approve_new_category__1": "true",
            "storage_location_id__1": str(bin_b_id),
        },
        follow_redirects=False,
    )
    assert save_batch.status_code == 303

    admin_after_save = await client.get("/admin")
    assert 'id="review-resume-global-bar"' not in admin_after_save.text

    fresh_capture = await client.get("/items/capture")
    assert 'class="capture-step1-card"' in fresh_capture.text
    assert 'class="capture-review-workspace"' not in fresh_capture.text


async def test_sync_analyze_and_global_banner_dismiss_keep_current_page(
    client: AsyncClient,
) -> None:
    async def _fake_single(*_args, **_kwargs):
        payload = {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "LM358 Dual Op-Amp",
                    "description": "Dual operational amplifier",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "is_new_category": False,
                    "suggested_unit": "pcs",
                    "detected_quantity": 3,
                    "mpn": "LM358DR",
                    "package": "SOIC-8",
                    "confidence": 0.91,
                }
            ]
        }
        return json.dumps(payload), TokenUsageMetrics(120, 60, 180)

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_single,
    ):
        sync_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "3x LM358DR SOIC-8", "storage_location_id": ""},
            headers={"HX-Request": "true"},
        )
    assert sync_resp.status_code == 200
    assert 'class="capture-review-workspace"' in sync_resp.text
    assert 'data-job-id="' in sync_resp.text

    # Leaving to /locations shows the resume banner, and returning restores the sync-analyzed draft
    locs_page = await client.get("/locations")
    assert 'id="review-resume-global-bar"' in locs_page.text

    returned = await client.get("/items/capture")
    assert returned.status_code == 200
    assert 'class="capture-review-workspace"' in returned.text
    assert "LM358DR" in returned.text
    assert "SOIC-8" in returned.text

    # Clicking Dismiss on the global banner while on /admin stays on /admin and clears the session
    dismiss_resp = await client.post(
        "/items/capture/jobs/dismiss",
        data={"return_to": "/admin?tab=llm"},
        follow_redirects=False,
    )
    assert dismiss_resp.status_code == 303
    assert dismiss_resp.headers["location"] == "/admin?tab=llm"

    after_dismiss = await client.get("/items/capture")
    assert 'class="capture-step1-card"' in after_dismiss.text
