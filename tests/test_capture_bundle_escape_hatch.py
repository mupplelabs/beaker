from __future__ import annotations

import html as html_lib
import io
import json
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
from app.services import AiJobService, AuthService, InventoryService
from app.services.llm_service import TokenUsageMetrics


def _make_bundle_png(width: int = 640, height: int = 480) -> bytes:
    img = Image.new("RGB", (width, height), (30, 41, 59))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_bundle_escape_test.db"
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


async def test_photo_dropzone_bundle_tip_en_and_de(client: AsyncClient) -> None:
    en_resp = await client.get("/items/capture")
    assert en_resp.status_code == 200
    assert 'data-testid="capture-dropzone-tip"' in en_resp.text
    assert (
        "Tip: Lay parts flat in a single layer (avoid rolled or stacked tape bundles)."
        in en_resp.text
    )

    client.cookies.set("beaker_locale", "de")
    de_resp = await client.get("/items/capture")
    assert de_resp.status_code == 200
    assert (
        "Tipp: Bauteile flach und einlagig auslegen (keine gerollten oder gestapelten Gurt-Bündel)."
        in de_resp.text
    )
    client.cookies.clear()


def test_inspector_js_single_box_manual_quantity_and_clear_boxes_undo_draw_flow() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    repo_root = Path(__file__).resolve().parents[1]
    script = r"""
    const fs = require("fs");
    const vm = require("vm");

    const enDict = JSON.parse(fs.readFileSync("app/locales/en.json", "utf8"));
    const scannerCode = fs.readFileSync("app/static/js/resistor_scanner.js", "utf8");
    const beakerCode = fs.readFileSync("app/static/js/beaker.js", "utf8");

    const storage = {};
    const docListeners = {};
    const registered = {};

    const sandbox = {
      console,
      Math,
      Number,
      String,
      Boolean,
      Array,
      Object,
      JSON,
      Date,
      Set,
      RegExp,
      Error,
      Uint8ClampedArray,
      setTimeout: (fn) => { fn(); return 1; },
      clearTimeout: () => {},
      queueMicrotask: (fn) => fn(),
      CustomEvent: function(name, opts) {
        this.type = name;
        this.detail = (opts && opts.detail) || null;
      },
      localStorage: {
        getItem: (k) => (Object.prototype.hasOwnProperty.call(storage, k) ? storage[k] : null),
        setItem: (k, v) => { storage[k] = String(v); },
        removeItem: (k) => { delete storage[k]; },
      },
      navigator: {},
      Alpine: {
        data: (name, factory) => { registered[name] = factory; },
      },
    };
    sandbox.window = sandbox;
    sandbox.window.innerWidth = 1440;
    sandbox.window.devicePixelRatio = 1;
    sandbox.window.BEAKER_LOCALE = "en";
    sandbox.window.BEAKER_I18N = enDict;
    sandbox.window.addEventListener = () => {};
    sandbox.window.removeEventListener = () => {};
    sandbox.window.dispatchEvent = () => {};
    sandbox.document = {
      documentElement: { getAttribute: () => "dark", setAttribute: () => {} },
      visibilityState: "visible",
      querySelector: () => null,
      getElementById: () => null,
      addEventListener: (ev, fn) => { docListeners[ev] = fn; },
      removeEventListener: () => {},
    };

    vm.createContext(sandbox);
    vm.runInContext(scannerCode, sandbox);
    vm.runInContext(beakerCode, sandbox);
    if (typeof docListeners["alpine:init"] === "function") {
      docListeners["alpine:init"]();
    }

    function makeInspector(initialItems, jobId = "job-bundle-1") {
      const inst = registered["footprintPicker"]("", "", initialItems.length);
      inst.$el = {
        dataset: {
          jobId,
          userId: "1",
          stagedImage: "/uploads/staging/bundle.jpg",
          preselectedLocation: "4",
          promptText: "",
          detections: "[]",
          inspectorItems: JSON.stringify(initialItems),
          savedInspectorState: "",
        },
        classList: { contains: () => false },
        querySelector: () => null,
        querySelectorAll: () => [],
      };
      inst.$refs = {};
      inst.$nextTick = (cb) => cb();
      inst.syncStateToServer = async () => {};
      sandbox.Image = function() {};
      inst.init();
      return inst;
    }

    // 1. Single-box item: detected_quantity=30 (and manual override) must NOT be reset to 1
    const singleInst = makeInspector([
      {
        uid: "item-0",
        included: true,
        name: "10kOhm Resistor",
        mpn: "",
        quantity: 30,
        quantityManualOverride: false,
        categoryPath: "Electronics > Resistors",
        componentClass: "resistor",
        boxes: [{ id: "box-0", x: 0.2, y: 0.25, w: 0.3, h: 0.18 }],
      },
    ], "job-single-qty");

    if (singleInst.items[0].quantity !== 30) {
      throw new Error("Expected initial 1-box quantity 30, got " + singleInst.items[0].quantity);
    }

    singleInst.items[0].quantity = 45;
    singleInst.markQuantityManual(0);
    singleInst.updateInspectorBoxRect(0, 0, { x: 0.22, y: 0.28, w: 0.34, h: 0.20 }, true);
    singleInst.commitInspectorBoxTransform(0, 0);
    singleInst.resetActiveBox(0);
    singleInst.setStageViewMode("loupe");
    singleInst.setStageViewMode("overview");

    if (singleInst.items[0].quantity !== 45) {
      throw new Error("Box move/reset/view switch must not reset manual quantity, got " + singleInst.items[0].quantity);
    }

    const snap = singleInst.serializeInspectorState();
    const restoredSingle = makeInspector([
      {
        uid: "item-0",
        included: true,
        name: "10kOhm Resistor",
        quantity: 1,
        boxes: [{ id: "box-0", x: 0.2, y: 0.25, w: 0.3, h: 0.18 }],
      },
    ], "job-single-qty");
    restoredSingle.applySavedSnapshot(snap);
    if (restoredSingle.items[0].quantity !== 45 || !restoredSingle.items[0].quantityManualOverride) {
      throw new Error("Saved snapshot must preserve manual quantity=45 on 1-box item");
    }

    // 2. Multi-box hallucinated bundle -> Clear Boxes -> Undo -> Clear Boxes -> + Draw Box (1 ref box) -> Quantity: 30
    const bundleInst = makeInspector([
      {
        uid: "item-0",
        included: true,
        name: "4.7 kOhm Resistor",
        quantity: 3,
        categoryPath: "Electronics > Resistors",
        componentClass: "resistor",
        boxes: [
          { id: "b-0", x: 0.10, y: 0.10, w: 0.20, h: 0.12 },
          { id: "b-1", x: 0.15, y: 0.18, w: 0.22, h: 0.12 },
          { id: "b-2", x: 0.20, y: 0.26, w: 0.20, h: 0.12 },
        ],
      },
      {
        uid: "item-1",
        included: true,
        name: "22 kOhm Resistor",
        quantity: 2,
        categoryPath: "Electronics > Resistors",
        componentClass: "resistor",
        boxes: [
          { id: "b-3", x: 0.42, y: 0.30, w: 0.18, h: 0.14 },
          { id: "b-4", x: 0.48, y: 0.40, w: 0.18, h: 0.14 },
        ],
      },
    ], "job-bundle-clear");

    if (bundleInst.totalBoxCount() !== 5) {
      throw new Error("Expected 5 initial hallucinated boxes, got " + bundleInst.totalBoxCount());
    }

    bundleInst.clearAllBoxes();
    if (bundleInst.totalBoxCount() !== 0 || bundleInst.allFlatBoxes().length !== 0) {
      throw new Error("clearAllBoxes must remove all boxes");
    }
    if (bundleInst.visibleItemIndices().length !== 1 || bundleInst.selectedBatchCount !== 1) {
      throw new Error("clearAllBoxes must collapse bundle down to 1 active part");
    }
    if (bundleInst.items[0].quantity !== 1) {
      throw new Error("clearAllBoxes should reset auto-counted multi-box quantity to 1, got " + bundleInst.items[0].quantity);
    }
    if (!bundleInst.canUndoClearBoxes()) {
      throw new Error("Undo must be available right after clearAllBoxes");
    }

    // Undo restores all 5 boxes and both items
    bundleInst.undoClearBoxes();
    if (bundleInst.totalBoxCount() !== 5 || bundleInst.selectedBatchCount !== 2 || bundleInst.items[0].quantity !== 3) {
      throw new Error("undoClearBoxes failed to restore previous boxes and quantities");
    }

    // Clear again, set manual Quantity: 30 BEFORE drawing 1 reference box, then draw 1 box -> stays 30 & 1 item!
    bundleInst.clearAllBoxes();
    bundleInst.items[0].quantity = 30;
    bundleInst.markQuantityManual(0);
    bundleInst.toggleDrawBoxMode();
    bundleInst.commitDrawnBox({ x: 0.30, y: 0.35, w: 0.25, h: 0.16 });

    if (bundleInst.totalBoxCount() !== 1 || bundleInst.items[0].boxes.length !== 1) {
      throw new Error("commitDrawnBox after Clear Boxes must attach 1 reference box to active item");
    }
    if (bundleInst.selectedBatchCount !== 1 || bundleInst.visibleItemIndices().length !== 1) {
      throw new Error("Drawing 1 reference box after Clear Boxes must keep exactly 1 selected item");
    }
    if (bundleInst.items[0].quantity !== 30) {
      throw new Error("Drawing 1 reference box must not overwrite manual Quantity=30, got " + bundleInst.items[0].quantity);
    }

    console.log("BUNDLE_ESCAPE_JS_OK");
    """

    proc = subprocess.run(
        [node_bin, "-e", script],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node JS check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "BUNDLE_ESCAPE_JS_OK" in proc.stdout


async def test_bundle_clear_boxes_and_single_box_manual_quantity_save_end_to_end(
    client: AsyncClient,
) -> None:
    bin_resp = await client.post("/api/locations", json={"name": "Resistor Drawer R3"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    async def _fake_bundle_llm(*_args, **_kwargs):
        payload = {
            "components": [
                {
                    "component_class": "resistor",
                    "suggested_name": "10 kOhm Resistor",
                    "description": "Metal film resistor bundle",
                    "category_path": ["Electronics", "Resistors"],
                    "is_new_category": False,
                    "suggested_unit": "pcs",
                    "detected_quantity": 1,
                    "value": "10 kΩ ±1%",
                    "package": "Axial",
                    "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
                    "confidence": 0.62,
                    "boxes": [
                        {"ymin": 0.10, "xmin": 0.12, "ymax": 0.24, "xmax": 0.44},
                        {"ymin": 0.16, "xmin": 0.18, "ymax": 0.32, "xmax": 0.50},
                        {"ymin": 0.24, "xmin": 0.14, "ymax": 0.40, "xmax": 0.48},
                    ],
                },
                {
                    "component_class": "resistor",
                    "suggested_name": "Hallucinated Bundle Ghost",
                    "description": "Overlapping tape artifact",
                    "category_path": ["Electronics", "Resistors"],
                    "is_new_category": False,
                    "suggested_unit": "pcs",
                    "detected_quantity": 1,
                    "value": "470 Ω ±5%",
                    "package": "Axial",
                    "confidence": 0.41,
                    "boxes": [
                        {"ymin": 0.45, "xmin": 0.20, "ymax": 0.62, "xmax": 0.58},
                    ],
                },
            ]
        }
        return json.dumps(payload), TokenUsageMetrics(180, 90, 270)

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_bundle_llm,
    ):
        start_resp = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "", "storage_location_id": str(bin_id)},
            files={"upload_image": ("bundle.png", _make_bundle_png(), "image/png")},
            headers={"HX-Request": "true"},
        )
        assert start_resp.status_code == 200
        running_job = AiJobService.get_running_job_for_user(1)
        if running_job and running_job.task:
            await running_job.task

    job = AiJobService.get_active_or_unconsumed_job_for_user(1)
    assert job is not None
    assert job.staged_image_url

    review_resp = await client.get("/items/capture")
    assert review_resp.status_code == 200
    html = review_resp.text
    assert 'id="inspector-clear-boxes-btn"' in html
    assert 'id="inspector-undo-clear-boxes-btn"' in html
    assert "Clear Boxes" in html

    client.cookies.set("beaker_locale", "de")
    de_review = await client.get("/items/capture")
    assert de_review.status_code == 200
    assert "Boxen leeren" in de_review.text
    assert "↺ Rückgängig" in de_review.text
    client.cookies.clear()

    # Persist inspector state after Clear Boxes + 1 drawn reference box + manual Quantity: 30
    state_payload = {
        "jobId": job.job_id,
        "userId": "1",
        "updatedAt": 1796500000999,
        "currentIndex": 0,
        "stageViewMode": "overview",
        "drawBoxMode": False,
        "items": [
            {
                "uid": "item-0",
                "included": True,
                "isManualBox": True,
                "name": "10 kOhm Resistor",
                "mpn": "",
                "quantity": 30,
                "quantityManualOverride": True,
                "categoryPath": "Electronics > Resistors",
                "approveNewCategory": True,
                "storageLocationId": str(bin_id),
                "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
                "value": "10 kΩ ±1%",
                "package": "Axial",
                "minQuantity": 2,
                "unit": "pcs",
                "componentClass": "resistor",
                "mergedIntoUid": "",
                "boxes": [{"id": "box-item-0-1", "x": 0.25, "y": 0.30, "w": 0.32, "h": 0.14}],
            },
            {
                "uid": "item-1",
                "included": False,
                "name": "Hallucinated Bundle Ghost",
                "quantity": 1,
                "mergedIntoUid": "item-0",
                "boxes": [],
            },
        ],
    }
    save_state_resp = await client.post(
        f"/items/capture/jobs/{job.job_id}/state",
        json=state_payload,
    )
    assert save_state_resp.status_code == 200

    reloaded = await client.get("/items/capture")
    assert reloaded.status_code == 200
    unescaped = html_lib.unescape(reloaded.text)
    assert '"quantity": 30' in unescaped
    assert '"quantityManualOverride": true' in unescaped

    # Submit resulting form (1 included item with 1 reference box and initial_quantity=30)
    create_resp = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": job.staged_image_url,
            "item_count": "2",
            "include__0": "true",
            "name__0": "10 kOhm Resistor",
            "category_path_str__0": "Electronics > Resistors",
            "approve_new_category__0": "true",
            "storage_location_id__0": str(bin_id),
            "initial_quantity__0": "30",
            "min_quantity__0": "2",
            "unit__0": "pcs",
            "attr_component_class__0": "resistor",
            "attr_value__0": "10 kΩ ±1%",
            "attr_package__0": "Axial",
            "bbox_json__0": json.dumps([0.30, 0.25, 0.44, 0.57]),
            "include__1": "",
            "name__1": "Hallucinated Bundle Ghost",
            "initial_quantity__1": "1",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    loc_header = create_resp.headers["location"]
    assert loc_header.startswith("/items/")
    created_item_id = int(loc_header.rsplit("/", 1)[-1])

    session_factory = get_session_factory()
    async with session_factory() as session:
        summary = await InventoryService.get_item_summary(session, created_item_id)
    assert summary is not None
    assert summary.item.name == "10 kOhm Resistor"
    assert summary.total_quantity == 30.0
