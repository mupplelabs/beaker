from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlmodel import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AiUsageLog
from app.services import AiJobService, AuthService, InventoryService


def _make_png_bytes(width: int = 800, height: int = 600) -> bytes:
    img = Image.new("RGB", (width, height), (36, 48, 64))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_capture_ux_test.db"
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


async def test_capture_start_three_tabs_compact_dropzone_and_single_note_toggle(
    client: AsyncClient,
) -> None:
    bin_resp = await client.post("/api/locations", json={"name": "Bench Tray A1"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    resp = await client.get(f"/items/capture?location_id={bin_id}")
    assert resp.status_code == 200
    html = resp.text

    # 3 distinct icon-only tabs in capture card header with title + aria-label tooltips
    assert 'id="capture-tab-photo"' in html
    assert 'id="capture-tab-text"' in html
    assert 'id="capture-tab-manual"' in html
    assert 'title="Photo / Webcam"' in html
    assert 'aria-label="Photo / Webcam"' in html
    assert 'title="Text / MPN"' in html
    assert 'aria-label="Text / MPN"' in html
    assert 'title="Manual Entry"' in html
    assert 'aria-label="Manual Entry"' in html
    assert "<span>Photo / Webcam</span>" not in html
    assert "<span>Text / MPN</span>" not in html
    assert "<span>Manual Entry</span>" not in html

    # Zero-click Photo / Webcam tab: compact dropzone + Live Webcam + target bin, NO Photo Ready card or Analyze button in Photo mode
    assert "1600 px" not in html
    assert 'data-auto-submit-photo="true"' in html
    assert 'data-initial-mode="photo"' in html
    assert 'class="capture-dropzone"' in html
    assert 'class="capture-preview-card"' not in html
    assert "✓ Photo Ready" not in html
    assert 'id="capture-prescan-open-btn"' not in html
    assert 'id="capture-target-bin"' in html
    assert f'value="{bin_id}" selected' in html
    assert 'id="capture-webcam-btn"' in html
    assert 'id="capture-note-toggle-btn"' in html
    assert "Add note / MPN hint" in html
    assert html.count('name="prompt_text"') == 1
    assert 'data-initial-note-open="false"' in html

    # Analyze button is strictly scoped to Text / MPN tab (hidden & disabled in Photo / Webcam mode) + Enter key handler
    assert 'id="capture-analyze-btn"' in html
    assert "x-show=\"inputMode === 'text'\"" in html
    assert '@keydown.enter="onPromptKeydown($event)"' in html

    # Manual Entry form rendered for instant switching without AI
    assert 'id="capture-manual-form"' in html
    assert 'action="/items/create"' in html
    assert 'id="manual-item-name"' in html
    assert 'id="manual-item-category"' in html
    assert 'id="manual-item-footprint"' in html
    assert 'id="manual-item-qty"' in html
    assert 'id="manual-item-location"' in html
    assert 'id="manual-item-photo"' in html

    # German locale check via /lang/de
    await client.get("/lang/de")
    resp_de = await client.get("/items/capture")
    assert resp_de.status_code == 200
    assert "Manuelle Eingabe" in resp_de.text
    assert "Notiz / MPN-Hinweis" in resp_de.text
    assert "1600 px" not in resp_de.text


async def test_manual_entry_saves_item_directly_without_llm_call(client: AsyncClient) -> None:
    bin_resp = await client.post("/api/locations", json={"name": "Resistor Cabinet R2"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    png_bytes = _make_png_bytes()

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=AssertionError("LLM must never be called for Manual Entry"),
    ):
        save_resp = await client.post(
            "/items/create",
            data={
                "name": "10kΩ 0805 Precision Resistor",
                "category_path_str": "Electronics > Resistors > SMD",
                "approve_new_category": "true",
                "attr_footprint": "Resistor_SMD:R_0805_2012Metric",
                "initial_quantity": "25",
                "storage_location_id": str(bin_id),
            },
            files={"photo": ("part.png", png_bytes, "image/png")},
            follow_redirects=False,
        )

    assert save_resp.status_code == 303
    item_url = save_resp.headers["location"]
    assert item_url.startswith("/items/")

    detail_resp = await client.get(item_url)
    assert detail_resp.status_code == 200
    assert "10kΩ 0805 Precision Resistor" in detail_resp.text
    assert "Resistor_SMD:R_0805_2012Metric" in detail_resp.text
    assert "Resistor Cabinet R2" in detail_resp.text
    assert "/uploads/item_" in detail_resp.text

    async with get_session_factory()() as session:
        usage_rows = (await session.execute(select(AiUsageLog))).scalars().all()
        assert len(usage_rows) == 0


async def test_running_ai_job_hides_locked_input_card_completely(client: AsyncClient) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_llm(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"components": []}

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_slow_llm):
        start_resp = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "20x NE555P DIP-8", "storage_location_id": ""},
            headers={"HX-Request": "true"},
        )
        assert start_resp.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in start_resp.text
        assert 'id="inspector-ai-progress-hud"' in start_resp.text
        assert 'id="ai-job-progress-bar"' in start_resp.text
        assert "Cancel AI Analysis" in start_resp.text
        assert 'class="capture-step1-card"' not in start_resp.text
        assert 'id="capture-analyze-form"' not in start_resp.text
        assert 'id="capture-manual-form"' not in start_resp.text

        await asyncio.wait_for(started.wait(), timeout=2.0)
        running_job = AiJobService.get_running_job_for_user(1)
        assert running_job is not None

        # Targeted HUD poll updates ONLY the floating foreground capsule (no image re-mount/flicker!)
        hud_poll_resp = await client.get(
            f"/items/capture/jobs/{running_job.job_id}/poll",
            headers={"HX-Request": "true", "HX-Target": "inspector-ai-progress-hud"},
        )
        assert hud_poll_resp.status_code == 200
        assert 'id="inspector-ai-progress-hud"' in hud_poll_resp.text
        assert 'class="capture-review-workspace' not in hud_poll_resp.text

        # Full poll endpoint while running renders locked Inspector + foreground HUD
        poll_resp = await client.get(f"/items/capture/jobs/{running_job.job_id}/poll")
        assert poll_resp.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in poll_resp.text
        assert 'id="ai-job-progress-bar"' in poll_resp.text
        assert 'class="capture-step1-card"' not in poll_resp.text

        # Direct GET /items/capture while running also renders locked Inspector + foreground HUD
        page_resp = await client.get("/items/capture")
        assert page_resp.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in page_resp.text
        assert 'id="ai-job-progress-bar"' in page_resp.text
        assert 'class="capture-step1-card"' not in page_resp.text

        # Cancelling a text-only job restores the 3-tab capture card directly on Text / MPN tab with note preserved
        cancel_resp = await client.post(
            f"/items/capture/jobs/{running_job.job_id}/cancel",
            headers={"HX-Request": "true", "HX-Target": "capture-review-stage"},
        )
        assert cancel_resp.status_code == 200
        assert 'class="capture-step1-card"' in cancel_resp.text
        assert 'data-initial-mode="text"' in cancel_resp.text
        assert 'data-initial-note-open="true"' in cancel_resp.text
        assert "20x NE555P DIP-8" in cancel_resp.text


async def test_zero_click_photo_flow_prescan_hit_vs_zero_hit_ai_and_reanalyze_escape_hatch(
    client: AsyncClient,
) -> None:
    bin_resp = await client.post("/api/locations", json={"name": "Passive Bin P4"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    # 1. Photo with >= 1 pre-scan resistor box (+ optional pre-selected target bin & note)
    #    -> opens Component Review Inspector IMMEDIATELY with 0 LLM calls!
    prescan_boxes = [
        {
            "xmin": 0.14,
            "ymin": 0.28,
            "xmax": 0.68,
            "ymax": 0.48,
            "vertical": False,
            "bandMode": 4,
            "bodyType": "carbon",
            "bands": ["brown", "black", "red", "gold"],
            "ohms": 1000,
            "tolerance": "±5%",
            "value": "1 kΩ ±5%",
            "name": "1 kOhm Resistor",
            "description": "Through-Hole Carbon Film Resistor, 1 kΩ ±5% (Axial)",
            "categoryPath": ["Electronics", "Resistors"],
            "package": "Axial",
            "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
            "componentClass": "resistor",
        }
    ]

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=AssertionError("LLM must NOT be called when local pre-scan finds >= 1 box"),
    ):
        hit_resp = await client.post(
            "/items/capture/jobs",
            data={
                "prompt_text": "batch note",
                "storage_location_id": str(bin_id),
                "prescan_resistors_json": json.dumps(prescan_boxes),
                "prescan_only": "true",
            },
            files={"upload_image": ("resistors.png", _make_png_bytes(), "image/png")},
            headers={"HX-Request": "true"},
        )

    assert hit_resp.status_code == 200
    inspector_html = hit_resp.text
    assert 'class="capture-review-workspace"' in inspector_html
    assert "client-resistor-prescan" in inspector_html
    assert "1 kOhm Resistor" in inspector_html
    assert f'data-preselected-location="{bin_id}"' in inspector_html
    assert f'value="{bin_id}" selected' in inspector_html
    assert 'id="stage-analyze-full-ai-btn"' in inspector_html
    assert 'id="telemetry-analyze-full-ai-btn"' not in inspector_html
    assert 'id="inspector-ai-prompt-hidden"' in inspector_html
    assert 'id="inspector-ai-note-toggle-btn"' in inspector_html
    assert 'title="Analyze Full Image with AI"' in inspector_html
    assert 'title="Add Note / MPN Hint for AI"' in inspector_html
    assert "<span>AI</span>" in inspector_html

    # Extract job_id & staged_image_url for 1-click `✨ Analyze Full Image with AI` escape hatch
    j_marker = 'data-job-id="'
    j_idx = inspector_html.index(j_marker) + len(j_marker)
    prescan_job_id = inspector_html[j_idx : inspector_html.index('"', j_idx)]
    s_marker = 'data-staged-image="'
    s_idx = inspector_html.index(s_marker) + len(s_marker)
    staged_url = inspector_html[s_idx : inspector_html.index('"', s_idx)]

    # 2. Clicking `✨ Analyze Full Image with AI` (+ optional MPN hint) triggers Vision AI job
    seen_prompts: list[str] = []

    async def _fake_vision_llm(*_args, **kwargs):
        seen_prompts.append(
            " ".join([str(a) for a in _args if isinstance(a, str)] + [str(v) for v in kwargs.values() if isinstance(v, str)])
        )
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "ATmega328P-PU Microcontroller",
                    "description": "8-bit AVR MCU DIP-28",
                    "category_path": ["Electronics", "Microcontrollers"],
                    "quantity": 1,
                    "ymin": 0.2,
                    "xmin": 0.2,
                    "ymax": 0.8,
                    "xmax": 0.8,
                    "ocr_text": "ATMEGA328P-PU",
                    "mpn": "ATmega328P-PU",
                    "package": "DIP-28",
                    "confidence": 0.97,
                }
            ]
        }

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_fake_vision_llm):
        reanalyze_resp = await client.post(
            "/items/capture/jobs/reanalyze-ai",
            data={
                "job_id": prescan_job_id,
                "staged_image_url": staged_url,
                "prompt_text": "ATmega328P DIP-28",
                "storage_location_id": str(bin_id),
            },
            headers={"HX-Request": "true"},
        )
        assert reanalyze_resp.status_code == 200
        assert 'id="ai-job-progress-bar"' in reanalyze_resp.text
        assert "Cancel AI Analysis" in reanalyze_resp.text
        re_job_id = json.loads(reanalyze_resp.headers["HX-Trigger"])["beakerAiJobState"]["jobId"]

        for _ in range(40):
            j_obj = AiJobService.get_job(re_job_id)
            if j_obj and j_obj.status == "completed":
                break
            await asyncio.sleep(0.05)

        polled_ai = await client.get(
            f"/items/capture/jobs/{re_job_id}/poll",
            headers={"HX-Request": "true"},
        )
        assert polled_ai.status_code == 200
        assert "ATmega328P-PU Microcontroller" in polled_ai.text
        assert "client-resistor-prescan" not in polled_ai.text
        assert f'data-preselected-location="{bin_id}"' in polled_ai.text
        assert any("ATmega328P DIP-28" in p for p in seen_prompts)

    await AiJobService.consume_for_user(get_session_factory()(), 1) if False else None

    # 3. Photo with 0 pre-scan boxes -> automatically starts Vision-LLM background job with progress & cancel!
    started_zero = asyncio.Event()
    release_zero = asyncio.Event()

    async def _controlled_vision_llm(*_args, **_kwargs):
        started_zero.set()
        await release_zero.wait()
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "LM358P Dual Op-Amp",
                    "description": "Dual operational amplifier",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 2,
                    "ymin": 0.15,
                    "xmin": 0.18,
                    "ymax": 0.65,
                    "xmax": 0.72,
                    "ocr_text": "LM358P",
                    "mpn": "LM358P",
                    "package": "DIP-8",
                    "confidence": 0.95,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_controlled_vision_llm,
    ):
        zero_hit_resp = await client.post(
            "/items/capture/jobs",
            data={
                "prompt_text": "",
                "storage_location_id": str(bin_id),
                "prescan_resistors_json": "",
                "prescan_only": "",
            },
            files={"upload_image": ("ic_tray.png", _make_png_bytes(), "image/png")},
            headers={"HX-Request": "true"},
        )
        assert zero_hit_resp.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in zero_hit_resp.text
        assert 'id="inspector-ai-progress-hud"' in zero_hit_resp.text
        assert 'id="ai-job-progress-bar"' in zero_hit_resp.text
        assert "disabled inert" in zero_hit_resp.text
        assert 'class="photo-bbox-stage"' in zero_hit_resp.text
        assert "Cancel AI Analysis" in zero_hit_resp.text
        await asyncio.wait_for(started_zero.wait(), timeout=2.0)

        zero_job_id = json.loads(zero_hit_resp.headers["HX-Trigger"])["beakerAiJobState"]["jobId"]
        release_zero.set()

        for _ in range(40):
            j_obj = AiJobService.get_job(zero_job_id)
            if j_obj and j_obj.status == "completed":
                break
            await asyncio.sleep(0.05)

        zero_polled = await client.get(
            f"/items/capture/jobs/{zero_job_id}/poll",
            headers={"HX-Request": "true", "HX-Target": "inspector-ai-progress-hud"},
        )
        assert zero_polled.status_code == 200
        assert zero_polled.headers.get("HX-Retarget") == "#capture-review-stage"
        assert zero_polled.headers.get("HX-Reswap") == "innerHTML"
        assert 'class="capture-review-workspace"' in zero_polled.text
        assert 'class="capture-review-workspace is-ai-analyzing"' not in zero_polled.text
        assert 'id="inspector-ai-progress-hud"' not in zero_polled.text
        assert "LM358P Dual Op-Amp" in zero_polled.text
        assert f'data-preselected-location="{bin_id}"' in zero_polled.text

    # 4. Cancelling a running PHOTO AI job unblurs & unlocks the photo directly inside the Inspector!
    started_cancel = asyncio.Event()
    hold_cancel = asyncio.Event()

    async def _held_vision_llm(*_args, **_kwargs):
        started_cancel.set()
        await hold_cancel.wait()
        return {"components": []}

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_held_vision_llm,
    ):
        photo_run_resp = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "", "storage_location_id": str(bin_id)},
            files={"upload_image": ("esp32_cancel.png", _make_png_bytes(), "image/png")},
            headers={"HX-Request": "true"},
        )
        assert photo_run_resp.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in photo_run_resp.text
        await asyncio.wait_for(started_cancel.wait(), timeout=2.0)
        p_job_id = json.loads(photo_run_resp.headers["HX-Trigger"])["beakerAiJobState"]["jobId"]

        photo_cancel_resp = await client.post(
            f"/items/capture/jobs/{p_job_id}/cancel",
            headers={"HX-Request": "true", "HX-Target": "capture-review-stage"},
        )
        assert photo_cancel_resp.status_code == 200
        assert 'class="capture-review-workspace"' in photo_cancel_resp.text
        assert 'class="capture-review-workspace is-ai-analyzing"' not in photo_cancel_resp.text
        assert 'id="inspector-ai-progress-hud"' not in photo_cancel_resp.text
        assert "client-offline-prescan" in photo_cancel_resp.text
        assert 'id="stage-analyze-full-ai-btn"' in photo_cancel_resp.text


def test_client_js_zero_click_photo_and_text_enter_key_contracts() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    repo_root = Path(__file__).resolve().parents[1]
    node_script = r"""
    const fs = require("fs");
    const vm = require("vm");

    let registered = {};
    const sandbox = {
      window: {
        addEventListener: () => {},
        removeEventListener: () => {},
        beakerT: (k) => k,
        beakerClearCaptureInspectorState: () => {},
        BeakerResistorScanner: {
          preScanImageElement: (img) => img._mockResistors || [],
        },
        htmx: {
          triggered: [],
          trigger(el, evt) {
            this.triggered.push({ id: el.id, evt, prescanJson: el._hidden.prescan_resistors_json, prescanOnly: el._hidden.prescan_only });
          },
        },
      },
      document: {
        addEventListener: (evt, cb) => {
          if (evt === "alpine:init") sandbox._alpineInit = cb;
        },
        getElementById: (id) => sandbox._form && sandbox._form.id === id ? sandbox._form : null,
      },
      Alpine: {
        data: (name, fn) => { registered[name] = fn; },
      },
      Image: class FakeImage {
        set src(v) {
          this._mockResistors = v.includes("with_resistor")
            ? [{ value: "10 kΩ ±5%", quantity: 1 }]
            : [];
          setImmediate(() => this.onload && this.onload());
        }
      },
      URL: { createObjectURL: (f) => "blob:" + f.name, revokeObjectURL: () => {} },
      setTimeout,
      clearTimeout,
      Promise,
      console,
    };
    sandbox.window.document = sandbox.document;
    sandbox.window.Alpine = sandbox.Alpine;
    vm.createContext(sandbox);
    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    vm.runInContext(code, sandbox);
    sandbox._alpineInit();

    function makeForm(hasHtmx = true) {
      const hidden = { webcam_image_base64: "", prescan_resistors_json: "", prescan_only: "" };
      const submitted = [];
      return {
        id: "capture-analyze-form",
        _hidden: hidden,
        _submitted: submitted,
        hasAttribute(attr) {
          return attr === "hx-post" ? hasHtmx : false;
        },
        requestSubmit() {
          submitted.push({
            prescanJson: hidden.prescan_resistors_json,
            prescanOnly: hidden.prescan_only,
          });
        },
        querySelector(sel) {
          const m = sel.match(/name="([^"]+)"/);
          if (!m) return null;
          const k = m[1];
          return {
            set value(v) { hidden[k] = v; },
            get value() { return hidden[k]; },
          };
        },
      };
    }

    (async () => {
      const form = makeForm();
      sandbox._form = form;
      const comp = registered.multimodalCapture();
      comp.$el = {
        dataset: { userId: "1", autoSubmitPhoto: "true", initialMode: "photo", initialNoteOpen: "false" },
        addEventListener: () => {},
        querySelector: (sel) => sel === "#capture-analyze-form" ? form : null,
      };
      comp.$refs = {};
      comp.$nextTick = (cb) => cb();
      comp.init();

      // 1) Upload photo WITH resistor -> auto-submits immediately with prescan_only="true"
      comp.onUploadFile({ target: { files: [{ name: "with_resistor.jpg", size: 20480 }] } });
      await new Promise((r) => setTimeout(r, 30));
      if (sandbox.window.htmx.triggered.length !== 1) throw new Error("Expected auto-submit on resistor photo");
      if (sandbox.window.htmx.triggered[0].prescanOnly !== "true") throw new Error("Expected prescanOnly=true");
      if (!sandbox.window.htmx.triggered[0].prescanJson.includes("10 k")) throw new Error("Expected prescanJson payload");

      // 2) Upload photo WITHOUT resistor (0 boxes) -> auto-submits immediately with empty prescan (triggers Vision AI job)
      comp.onUploadFile({ target: { files: [{ name: "esp32_module.jpg", size: 40960 }] } });
      await new Promise((r) => setTimeout(r, 30));
      if (sandbox.window.htmx.triggered.length !== 2) throw new Error("Expected auto-submit on 0-box photo");
      if (sandbox.window.htmx.triggered[1].prescanOnly !== "") throw new Error("Expected empty prescanOnly on 0-box photo");
      if (sandbox.window.htmx.triggered[1].prescanJson !== "") throw new Error("Expected empty prescanJson on 0-box photo");

      // 3) Text / MPN mode: Enter submits, Shift+Enter inserts newline without submitting
      comp.setInputMode("text");
      let prevented = false;
      comp.onPromptKeydown({
        key: "Enter",
        shiftKey: true,
        target: { value: "10x NE555P" },
        preventDefault: () => { prevented = true; },
      });
      if (prevented || sandbox.window.htmx.triggered.length !== 2) {
        throw new Error("Shift+Enter must not submit");
      }
      comp.onPromptKeydown({
        key: "Enter",
        shiftKey: false,
        target: { value: "10x NE555P" },
        preventDefault: () => { prevented = true; },
      });
      if (!prevented || sandbox.window.htmx.triggered.length !== 3) {
        throw new Error("Enter in Text / MPN mode must submit");
      }

      // 4) Dashboard form without hx-post uses native form.requestSubmit() after client pre-scan
      const dashForm = makeForm(false);
      sandbox._form = dashForm;
      const dashComp = registered.multimodalCapture();
      dashComp.$el = {
        dataset: { userId: "1", autoSubmitPhoto: "true", initialMode: "photo", initialNoteOpen: "false", clearInspectorOnInit: "false" },
        addEventListener: () => {},
        querySelector: (sel) => sel === "#capture-analyze-form" ? dashForm : null,
      };
      dashComp.$refs = {};
      dashComp.$nextTick = (cb) => cb();
      dashComp.init();

      dashComp.onUploadFile({ target: { files: [{ name: "with_resistor.jpg", size: 20480 }] } });
      await new Promise((r) => setTimeout(r, 30));
      if (dashForm._submitted.length !== 1) throw new Error("Expected native requestSubmit on Dashboard photo upload");
      if (dashForm._submitted[0].prescanOnly !== "true") throw new Error("Expected prescanOnly=true on Dashboard photo upload");

      console.log("ZERO_CLICK_JS_OK");
    })().catch((err) => {
      console.error(err);
      process.exit(1);
    });
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node JS check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "ZERO_CLICK_JS_OK" in proc.stdout


def test_capture_responsive_desktop_1440x900_and_mobile_375x812_css_contracts() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    css = (repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert ".capture-step1-shell" in css
    assert ".capture-mode-tabs" in css
    assert "@media (max-width: 500px)" in css
    assert ".capture-dropzone.is-submitting" in css
    assert ".capture-dropzone-busy" in css
    assert "min-block-size: 118px;" in css


async def test_configurable_auto_llm_on_empty_prescan_admin_and_capture_toggle(
    client: AsyncClient,
) -> None:
    # 1. Default is enabled (auto_llm_on_empty_prescan = True) on both /items/capture and /admin
    cap_default = await client.get("/items/capture")
    assert cap_default.status_code == 200
    assert 'id="capture-auto-llm-toggle"' in cap_default.text
    assert 'data-auto-llm-empty="true"' in cap_default.text

    admin_page = await client.get("/admin?tab=llm")
    assert admin_page.status_code == 200
    assert 'id="llm-auto-analyze-empty-prescan"' in admin_page.text

    # 2. Disable automatic Vision AI for 0-hit photos via /admin/settings/llm
    save_admin = await client.post(
        "/admin/settings/llm",
        data={
            "provider": "openai_compatible",
            "base_url": "http://localhost:1234/v1",
            "model": "qwen2.5-vl",
            "api_key": "",
            # unchecked checkbox omits auto_llm_on_empty_prescan
        },
        headers={"HX-Request": "true"},
    )
    assert save_admin.status_code == 200

    cap_disabled = await client.get("/items/capture")
    assert cap_disabled.status_code == 200
    assert 'data-auto-llm-empty="false"' in cap_disabled.text

    # 3. Upload a photo with 0 offline resistor hits while auto-LLM is disabled:
    #    MUST open immediately in Component Review Inspector with 0 LLM calls and `✨ Analyze Full Image with AI` ready!
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=AssertionError("LLM must NOT be called automatically when auto_llm_on_empty_prescan is disabled"),
    ):
        no_ai_resp = await client.post(
            "/items/capture/jobs",
            data={
                "prompt_text": "",
                "storage_location_id": "",
                "prescan_resistors_json": "",
                "prescan_only": "",
            },
            files={"upload_image": ("esp32_c3_board.png", _make_png_bytes(), "image/png")},
            headers={"HX-Request": "true"},
        )

    assert no_ai_resp.status_code == 200
    assert 'class="capture-review-workspace"' in no_ai_resp.text
    assert "client-offline-prescan" in no_ai_resp.text
    assert 'id="stage-analyze-full-ai-btn"' in no_ai_resp.text
    assert 'id="telemetry-analyze-full-ai-btn"' not in no_ai_resp.text
    assert 'title="Analyze Full Image with AI"' in no_ai_resp.text
    assert "<span>AI</span>" in no_ai_resp.text

    # 4. Re-enable via /items/capture quick toggle endpoint and verify persistence
    toggle_resp = await client.post(
        "/items/capture/settings/auto-llm",
        json={"enabled": True},
    )
    assert toggle_resp.status_code == 200
    assert toggle_resp.json()["auto_llm_on_empty_prescan"] is True

    await client.post("/items/capture/jobs/dismiss", headers={"HX-Request": "true"})
    cap_reenabled = await client.get("/items/capture")
    assert 'data-auto-llm-empty="true"' in cap_reenabled.text


async def test_dashboard_and_capture_share_partial_and_transition_seamlessly_to_inspector(
    client: AsyncClient,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    partial_path = repo_root / "app" / "templates" / "partials" / "_capture_card.html"
    assert partial_path.exists()
    assert not (repo_root / "app" / "templates" / "partials" / "capture_input_card.html").exists()

    dash_tpl = (repo_root / "app" / "templates" / "dashboard.html").read_text(encoding="utf-8")
    cap_rev_tpl = (repo_root / "app" / "templates" / "partials" / "capture_review.html").read_text(encoding="utf-8")
    assert '{% include "partials/_capture_card.html" %}' in dash_tpl
    assert '{% include "partials/_capture_card.html" %}' in cap_rev_tpl

    bin_resp = await client.post("/api/locations", json={"name": "Dashboard Bin D1"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    # 1. Dashboard (/) in Intake / Kiosk preset renders the exact streamlined 3-tab capture card
    preset_resp = await client.post(
        "/dashboard/layout/preset",
        data={"preset": "intake_kiosk"},
        follow_redirects=False,
    )
    assert preset_resp.status_code == 303
    dash_resp = await client.get(f"/?location_id={bin_id}")
    assert dash_resp.status_code == 200
    dhtml = dash_resp.text
    assert 'class="capture-step1-card"' in dhtml
    assert 'id="capture-tab-photo"' in dhtml
    assert 'id="capture-tab-text"' in dhtml
    assert 'id="capture-tab-manual"' in dhtml
    assert 'class="capture-dropzone"' in dhtml
    assert 'id="capture-webcam-btn"' in dhtml
    assert 'id="capture-note-toggle-btn"' in dhtml
    assert 'id="capture-analyze-form"' in dhtml
    assert 'hx-target="#capture-review-stage"' not in dhtml
    assert 'id="capture-manual-form"' in dhtml
    assert dhtml.count('name="prompt_text"') == 1
    assert f'value="{bin_id}" selected' in dhtml
    assert 'id="dashboard-quick-capture-form"' not in dhtml
    assert 'id="dash-camera-input"' not in dhtml
    assert 'id="dash-file-input"' not in dhtml
    assert 'id="dashboard-analyze-btn"' not in dhtml

    # 2. Dashboard photo upload with client pre-scan + Target Bin transitions directly into /items/capture Inspector
    prescan_payload = json.dumps(
        [
            {
                "value": "4.7 kΩ ±5%",
                "ohms": 4700,
                "tolerance": "±5%",
                "bands": ["yellow", "violet", "red", "gold"],
                "quantity": 2,
                "confidence": 0.94,
                "boxes": [
                    {"xmin": 0.12, "ymin": 0.2, "xmax": 0.42, "ymax": 0.35},
                    {"xmin": 0.14, "ymin": 0.5, "xmax": 0.44, "ymax": 0.65},
                ],
            }
        ]
    )
    prescan_post = await client.post(
        "/items/capture/jobs",
        data={
            "prompt_text": "",
            "storage_location_id": str(bin_id),
            "prescan_resistors_json": prescan_payload,
            "prescan_only": "true",
            "auto_llm_on_empty": "true",
        },
        files={"upload_image": ("resistors.png", _make_png_bytes(), "image/png")},
        follow_redirects=False,
    )
    assert prescan_post.status_code == 303
    prescan_target = prescan_post.headers["location"]
    assert prescan_target.startswith("/items/capture?job_id=")

    inspector_resp = await client.get(prescan_target)
    assert inspector_resp.status_code == 200
    assert 'class="capture-review-workspace"' in inspector_resp.text
    assert 'class="capture-step1-card"' not in inspector_resp.text
    assert "4.7 kΩ" in inspector_resp.text
    assert f'value="{bin_id}" selected' in inspector_resp.text

    await client.post("/items/capture/jobs/dismiss", headers={"HX-Request": "true"})

    # 3. Dashboard Text / MPN lookup + Target Bin transitions directly into /items/capture Inspector with active AI job
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_llm(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "STM32G031F8P6",
                    "description": "Arm Cortex-M0+ MCU TSSOP-20",
                    "category_path": ["Electronics", "Microcontrollers"],
                    "quantity": 5,
                    "mpn": "STM32G031F8P6",
                    "package": "TSSOP-20",
                    "confidence": 0.95,
                }
            ]
        }

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_slow_llm):
        text_post = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "5x STM32G031F8P6", "storage_location_id": str(bin_id)},
            follow_redirects=False,
        )
        assert text_post.status_code == 303
        text_target = text_post.headers["location"]
        assert text_target.startswith("/items/capture?job_id=")

        await asyncio.wait_for(started.wait(), timeout=2.0)
        running_inspector = await client.get(text_target)
        assert running_inspector.status_code == 200
        assert 'class="capture-review-workspace is-ai-analyzing"' in running_inspector.text
        assert 'id="inspector-ai-progress-hud"' in running_inspector.text
        assert f'value="{bin_id}" selected' in running_inspector.text

        release.set()
        job_id = text_target.split("job_id=", 1)[1]
        job = AiJobService.get_job(job_id)
        if job and job.task:
            await job.task

    done_inspector = await client.get(text_target)
    assert done_inspector.status_code == 200
    assert "STM32G031F8P6" in done_inspector.text
    assert f'value="{bin_id}" selected' in done_inspector.text

