from __future__ import annotations

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService
from app.services.llm_service import DEFAULT_CROP_VISION_PROMPT, DEFAULT_VISION_PROMPT

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int = 800, height: int = 500) -> bytes:
    img = Image.new("RGB", (width, height), (236, 240, 245))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_resistor_scanner_test.db"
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


def test_electronics_prompt_enforces_individual_axial_boxes_and_resistor_vs_inductor() -> None:
    prompt_txt = (REPO_ROOT / "plugins" / "electronics" / "prompt.txt").read_text(encoding="utf-8")
    assert "individual bounding boxes per single component" in prompt_txt
    assert "NEVER draw a single collective/group bounding box" in prompt_txt
    assert "Through-Hole Resistor" in prompt_txt
    assert 'NEVER as `Inductor`' in prompt_txt

    assert "NEVER draw one collective group box" in DEFAULT_VISION_PROMPT
    assert "Through-Hole Resistor" in DEFAULT_VISION_PROMPT
    assert "NEVER 'inductor'" in DEFAULT_VISION_PROMPT
    assert "Through-Hole Resistor" in DEFAULT_CROP_VISION_PROMPT


def test_client_resistor_scanner_4band_5band_flip_vertical_and_taped_row_prescan() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to execute client-side JS scanner unit tests"

    node_script = r"""
    const Scanner = require("./app/static/js/resistor_scanner.js");

    // 1. IEC 60062 4-Band & 5-Band calculations + Flip + Manual band edit
    const calc4 = Scanner.calculateFromBands(["yellow", "violet", "yellow", "gold"], 4, "carbon", "en");
    const calc5 = Scanner.calculateFromBands(["yellow", "violet", "black", "orange", "brown"], 5, "metal", "en");

    // Reversed 4-band (value bands reversed with gold tolerance on right)
    const flipped4Val = Scanner.flipBands(["red", "violet", "yellow", "gold"], 4);
    const flipped4Calc = Scanner.calculateFromBands(flipped4Val, 4, "carbon", "en");

    // Reversed 5-band (tolerance brown accidentally read at index 0)
    const flipped5All = Scanner.flipBands(["brown", "orange", "black", "violet", "yellow"], 5);
    const flipped5Calc = Scanner.calculateFromBands(flipped5All, 5, "metal", "en");

    // Helper: create synthetic RGBA buffer with background & painted rectangles
    function makeBuffer(w, h, bgRgb) {
      const buf = new Uint8ClampedArray(w * h * 4);
      for (let i = 0; i < w * h; i++) {
        buf[i * 4] = bgRgb[0];
        buf[i * 4 + 1] = bgRgb[1];
        buf[i * 4 + 2] = bgRgb[2];
        buf[i * 4 + 3] = 255;
      }
      return buf;
    }

    function fillRect(buf, w, h, x1, y1, rw, rh, rgb) {
      const xEnd = Math.min(w, x1 + rw);
      const yEnd = Math.min(h, y1 + rh);
      for (let y = Math.max(0, y1); y < yEnd; y++) {
        for (let x = Math.max(0, x1); x < xEnd; x++) {
          const p = (y * w + x) * 4;
          buf[p] = rgb[0];
          buf[p + 1] = rgb[1];
          buf[p + 2] = rgb[2];
          buf[p + 3] = 255;
        }
      }
    }

    // 2. Stage-3 pixel profile scan: 4-band Beige Carbon resistor (Yellow-Violet-Yellow-Gold = 470 kΩ ±5%)
    // Placed backwards (Gold on left with wider gap!) to verify ring-gap asymmetry auto-reversal!
    const strip4 = makeBuffer(360, 90, [215, 185, 142]); // Beige carbon body
    fillRect(strip4, 360, 90, 62, 12, 14, 66, [201, 158, 42]);   // Gold (left, wide gap -> 140)
    fillRect(strip4, 360, 90, 148, 12, 14, 66, [242, 204, 15]);  // Yellow
    fillRect(strip4, 360, 90, 186, 12, 14, 66, [128, 42, 168]);  // Violet
    fillRect(strip4, 360, 90, 224, 12, 14, 66, [242, 204, 15]);  // Yellow
    const scan4 = Scanner.analyzeHorizontalStripImageData(strip4, 360, 90, 0.5);

    // 3. Stage-3 pixel profile scan: 5-band Blue Metal-Film resistor (Brown-Black-Black-Red-Brown = 10 kΩ ±1%)
    const strip5 = makeBuffer(360, 90, [68, 158, 218]); // Blue metal-film body
    fillRect(strip5, 360, 90, 66, 12, 12, 66, [124, 63, 28]);    // Brown (1)
    fillRect(strip5, 360, 90, 98, 12, 12, 66, [20, 20, 22]);     // Black (0)
    fillRect(strip5, 360, 90, 130, 12, 12, 66, [20, 20, 22]);    // Black (0)
    fillRect(strip5, 360, 90, 162, 12, 12, 66, [215, 32, 32]);   // Red (x100)
    fillRect(strip5, 360, 90, 236, 12, 12, 66, [124, 63, 28]);   // Brown (±1%, wider gap)
    const scan5 = Scanner.analyzeHorizontalStripImageData(strip5, 360, 90, 0.5);

    // 4. Stage-0 Connected-Components on 8 vertical taped resistors in a row (320x200)
    const sceneW = 320, sceneH = 200;
    const tapedBuf = makeBuffer(sceneW, sceneH, [235, 239, 244]); // Neutral light bench background
    for (let i = 0; i < 8; i++) {
      const rx = 24 + i * 35;
      const ry = 55;
      const rw = 16;
      const rh = 86;
      // Silver wire leads top & bottom
      fillRect(tapedBuf, sceneW, sceneH, rx + 7, 18, 2, 37, [168, 174, 182]);
      fillRect(tapedBuf, sceneW, sceneH, rx + 7, 141, 2, 40, [168, 174, 182]);
      // Beige axial body
      fillRect(tapedBuf, sceneW, sceneH, rx, ry, rw, rh, [214, 182, 138]);
      // 4 horizontal rings along vertical body: Red - Red - Red - Gold (2.2 kΩ ±5%)
      fillRect(tapedBuf, sceneW, sceneH, rx, ry + 14, rw, 7, [215, 32, 32]);
      fillRect(tapedBuf, sceneW, sceneH, rx, ry + 28, rw, 7, [215, 32, 32]);
      fillRect(tapedBuf, sceneW, sceneH, rx, ry + 42, rw, 7, [215, 32, 32]);
      fillRect(tapedBuf, sceneW, sceneH, rx, ry + 66, rw, 7, [201, 158, 42]);
    }
    const clusters = Scanner.locateResistorBodiesInRgba(tapedBuf, sceneW, sceneH, 640, 400);

    console.log(JSON.stringify({
      calc4Value: calc4.formattedValue,
      calc4Name: calc4.componentName,
      calc5Value: calc5.formattedValue,
      calc5Body: calc5.bodyType,
      flipped4Value: flipped4Calc.formattedValue,
      flipped5Value: flipped5Calc.formattedValue,
      scan4Detected: scan4.detected,
      scan4Mode: scan4.bandMode,
      scan4Body: scan4.bodyType,
      scan4Value: scan4.formattedValue,
      scan5Detected: scan5.detected,
      scan5Mode: scan5.bandMode,
      scan5Body: scan5.bodyType,
      scan5Value: scan5.formattedValue,
      tapedCount: clusters.length,
      tapedAllVertical: clusters.every(c => c.vertical === true),
      tapedOrderedLeftToRight: clusters.every((c, idx) => idx === 0 || c.x1 > clusters[idx - 1].x1),
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["calc4Value"] == "470 kΩ ±5%"
    assert res["calc4Name"] == "470 kOhm Resistor"
    assert res["calc5Value"] == "470 kΩ ±1%"
    assert res["calc5Body"] == "metal"
    assert res["flipped4Value"] == "4.7 kΩ ±5%"
    assert res["flipped5Value"] == "470 kΩ ±1%"

    assert res["scan4Detected"] is True
    assert res["scan4Mode"] == 4
    assert res["scan4Body"] == "carbon"
    assert res["scan4Value"] == "470 kΩ ±5%"

    assert res["scan5Detected"] is True
    assert res["scan5Mode"] == 5
    assert res["scan5Body"] == "metal"
    assert res["scan5Value"] == "10 kΩ ±1%"

    assert res["tapedCount"] == 8
    assert res["tapedAllVertical"] is True
    assert res["tapedOrderedLeftToRight"] is True


def test_inspector_live_band_correction_batch_apply_and_group_merge() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    const fs = require("fs");
    const Scanner = require("./app/static/js/resistor_scanner.js");
    const deDict = JSON.parse(fs.readFileSync("app/locales/de.json", "utf8"));

    const registered = {};
    global.BeakerResistorScanner = Scanner;
    global.window = {
      BEAKER_I18N: deDict,
      BeakerResistorScanner: Scanner,
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => {},
    };
    global.document = {
      documentElement: { getAttribute: (k) => (k === "lang" ? "de" : null) },
      addEventListener: () => {},
      removeEventListener: () => {},
      getElementById: () => null,
    };
    global.localStorage = {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    };
    global.Alpine = {
      data: (name, fn) => { registered[name] = fn; },
    };

    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    eval(code);
    const m = code.match(/document\.addEventListener\("alpine:init",\s*\(\)\s*=>\s*\{([\s\S]*)\}\);\s*$/);
    if (m) { eval(m[1]); }

    // Build 8 taped resistor items (initial LLM draft had generic values)
    const initItems = Array.from({ length: 8 }, (_, i) => ({
      uid: `item-${i}`,
      included: true,
      name: "Resistor",
      mpn: "",
      quantity: 1,
      categoryPath: "Electronics > Resistors",
      isNewCategory: false,
      approveNewCategory: true,
      storageLocationId: "",
      footprint: Scanner.DEFAULT_AXIAL_FOOTPRINT,
      imageUrl: "",
      library: "Resistor_THT",
      description: "",
      value: "2.2 kΩ ±5%",
      package: "Axial",
      componentClass: "resistor",
      resistorBandMode: 4,
      resistorBodyType: "carbon",
      resistorBands: ["red", "red", "red", "gold"],
      boxes: [{ id: `box-${i}`, x: 0.05 + i * 0.1, y: 0.2, w: 0.06, h: 0.5 }],
    }));

    const inst = registered.footprintPicker(Scanner.DEFAULT_AXIAL_FOOTPRINT, "", 8);
    inst.$el = {
      dataset: {
        jobId: "job-taped-8",
        userId: "1",
        stagedImage: "",
        inspectorItems: JSON.stringify(initItems),
        detections: "[]",
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    inst.$refs = {};
    inst.$nextTick = (cb) => cb();
    inst.lookupForIndex = () => {};
    inst.init();

    // 1. Verify category recognition & initial 4-band state
    const initialIsRes = inst.isResistorItem(0);
    const initialBatchLabel = inst.applyAllResistorsLabel();
    const initialMergeLabel = inst.mergeResistorsGroupLabel();

    // 2. Manual 1-click band correction on item #0: Yellow (4) -> Violet (7) -> Yellow (x10k) => 470 kΩ ±5%
    inst.setResistorActiveSlot(0, 0);
    inst.pickResistorBandColor(0, "yellow"); // auto-advances to slot 1
    inst.pickResistorBandColor(0, "violet"); // auto-advances to slot 2
    inst.pickResistorBandColor(0, "yellow"); // auto-advances to slot 3

    const afterManualEdit = {
      value: inst.items[0].value,
      name: inst.items[0].name,
      description: inst.items[0].description,
    };

    // 3. Switch to 5-Band & Flip check on item #1
    inst.setResistorMode(1, 5);
    const item1Mode5 = {
      mode: inst.resistorBandModeFor(1),
      body: inst.resistorBodyTypeFor(1),
      value: inst.items[1].value,
    };

    // 4. Batch Apply ("Auf alle 8 Widerstände anwenden") from item #0 -> all 8 items receive 470 kΩ ±5%
    inst.applyToAllResistors(0);
    const allAppliedMatch = inst.items.every(
      (it) => it.value === "470 kΩ ±5%" && it.name === "470 kOhm Widerstand" && it.package === "Axial"
    );
    const applyFeedback = inst.resistorBatchFeedback;

    // 5. Batch Merge ("Als 1 Gruppe (8×) zusammenfassen") -> 1 included group with quantity 8 & 8 boxes
    inst.mergeResistorsAsGroup(0);
    const selectedAfterMerge = inst.selectedBatchCount;
    const anchorQty = inst.items[0].quantity;
    const anchorBoxCount = inst.items[0].boxes.length;
    const ghostDefinedAndExcluded = inst.items.slice(1).every(
      (it) => it !== undefined && it.included === false && Boolean(it.mergedIntoUid)
    );
    const visibleSteps = inst.visibleItemIndices();
    const mergeFeedback = inst.resistorBatchFeedback;

    console.log(JSON.stringify({
      initialIsRes,
      initialBatchLabel,
      initialMergeLabel,
      afterManualEdit,
      item1Mode5,
      allAppliedMatch,
      applyFeedback,
      selectedAfterMerge,
      anchorQty,
      anchorBoxCount,
      ghostDefinedAndExcluded,
      visibleSteps,
      mergeFeedback,
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["initialIsRes"] is True
    assert res["initialBatchLabel"] == "Auf alle 8 Widerstände anwenden"
    assert res["initialMergeLabel"] == "Als 1 Gruppe (8×) zusammenfassen"

    assert res["afterManualEdit"]["value"] == "470 kΩ ±5%"
    assert res["afterManualEdit"]["name"] == "470 kOhm Widerstand"
    assert "470 kΩ ±5%" in res["afterManualEdit"]["description"]

    assert res["item1Mode5"]["mode"] == 5
    assert res["item1Mode5"]["body"] == "metal"
    assert "2.2 kΩ" in res["item1Mode5"]["value"]

    assert res["allAppliedMatch"] is True
    assert "8 Widerstände" in res["applyFeedback"]

    assert res["selectedAfterMerge"] == 1
    assert res["anchorQty"] == 8
    assert res["anchorBoxCount"] == 8
    assert res["ghostDefinedAndExcluded"] is True
    assert res["visibleSteps"] == [0]
    assert "(8×)" in res["mergeFeedback"]


async def test_prescan_capture_flow_batch_import_and_responsive_1440x900_375x812(
    client: AsyncClient,
) -> None:
    # 1. Step 1 (/items/capture) includes resistor_scanner.js and pre-scan hidden inputs
    step1 = await client.get("/items/capture")
    assert step1.status_code == 200
    s1_html = step1.text
    assert "/static/js/resistor_scanner.js" in s1_html
    assert 'name="prescan_resistors_json"' in s1_html
    assert 'data-auto-submit-photo="true"' in s1_html
    assert 'id="capture-prescan-open-btn"' not in s1_html
    assert 'class="capture-preview-card"' not in s1_html

    # 2. Submit 8 pre-scanned taped axial resistors to POST /items/capture/jobs (HTMX)
    #    Verifies zero LLM collective-box / inductor misclassification and instant individual boxes!
    prescan_payload = [
        {
            "xmin": round(0.06 + i * 0.11, 4),
            "ymin": 0.22,
            "xmax": round(0.11 + i * 0.11, 4),
            "ymax": 0.76,
            "vertical": True,
            "bandMode": 4,
            "bodyType": "carbon",
            "bands": ["yellow", "violet", "yellow", "gold"],
            "ohms": 470000,
            "tolerance": "±5%",
            "value": "470 kΩ ±5%",
            "name": "470 kOhm Widerstand",
            "description": "Bedrahteter Kohleschicht-Widerstand, 470 kΩ ±5% (4-Ring: Gelb–Violett–Gelb–Gold, Axial)",
            "categoryPath": ["Electronics", "Resistors"],
            "package": "Axial",
            "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
            "componentClass": "resistor",
        }
        for i in range(8)
    ]

    resp = await client.post(
        "/items/capture/jobs",
        data={
            "prompt_text": "",
            "prescan_resistors_json": json.dumps(prescan_payload),
            "prescan_only": "true",
        },
        files={"upload_image": ("taped_resistors.png", _make_png_bytes(), "image/png")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    inspector_html = resp.text

    # Verify COLOR CODE ANALYSIS widget & batch controls are rendered in the inspector
    assert "COLOR CODE ANALYSIS" in inspector_html
    assert 'data-testid="color-code-analysis"' in inspector_html
    assert 'data-testid="resistor-mode-4-btn"' in inspector_html
    assert 'data-testid="resistor-mode-5-btn"' in inspector_html
    assert 'data-testid="resistor-scan-btn"' in inspector_html
    assert 'data-testid="resistor-flip-btn"' in inspector_html
    assert 'data-testid="resistor-apply-all-btn"' in inspector_html
    assert 'data-testid="resistor-merge-group-btn"' in inspector_html
    assert "client-resistor-prescan" in inspector_html
    assert "R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal" in inspector_html
    assert "470 kOhm Widerstand" in inspector_html

    # 3. Verify merged 1-group (8×) submission via /items/create-batch stores exactly 1 item with stock=8
    bin_resp = await client.post("/api/locations", json={"name": "Resistor Drawer R1"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    form_data: dict[str, str] = {
        "staged_image_url": "",
        "item_count": "8",
        "include__0": "true",
        "name__0": "470 kOhm Resistor",
        "description__0": "Through-Hole Carbon Film Resistor, 470 kΩ ±5% (Axial)",
        "category_path_str__0": "Electronics > Resistors",
        "approve_new_category__0": "true",
        "storage_location_id__0": str(bin_id),
        "initial_quantity__0": "8",
        "min_quantity__0": "2",
        "unit__0": "pcs",
        "attr_component_class__0": "resistor",
        "attr_value__0": "470 kΩ ±5%",
        "attr_package__0": "Axial",
        "attr_footprint__0": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
    }
    for ghost_idx in range(1, 8):
        form_data[f"include__{ghost_idx}"] = ""
        form_data[f"name__{ghost_idx}"] = "470 kOhm Resistor"

    batch_resp = await client.post("/items/create-batch", data=form_data)
    assert batch_resp.status_code == 303

    inv_resp = await client.get("/api/items")
    assert inv_resp.status_code == 200
    items_json = inv_resp.json()
    created = [it for it in items_json if it["name"] == "470 kOhm Resistor"]
    assert len(created) == 1
    assert created[0]["total_quantity"] == 8.0
    assert created[0]["attributes"]["value"] == "470 kΩ ±5%"
    assert created[0]["attributes"]["package"] == "Axial"

    # 4. Verify responsive CSS contracts for Desktop (1440x900), Mobile (375x812), and Kiosk (>=48px)
    css_text = (REPO_ROOT / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert ".resistor-analyzer-card" in css_text
    assert "grid-template-columns: repeat(6, minmax(0, 1fr));" in css_text
    assert "@media (max-width: 767px)" in css_text
    assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in css_text
    assert "min-height: 44px;" in css_text
    assert "body.kiosk-mode .resistor-palette-swatch" in css_text
    assert "min-height: 48px;" in css_text

    # Compute exact grid geometry at 1440x900 (55% inspector pane) and 375x812 (stacked single-column mobile)
    desktop_vp_w, _desktop_vp_h = 1440, 900
    mobile_vp_w, _mobile_vp_h = 375, 812
    desktop_inspector_w = int(desktop_vp_w * 0.55) - 48  # padding/gap allowance
    desktop_swatch_col_w = (desktop_inspector_w - 5 * 6) / 6
    mobile_card_inner_w = mobile_vp_w - 24 - 24  # page + card horizontal padding
    mobile_swatch_col_w = (mobile_card_inner_w - 3 * 6) / 4

    assert desktop_swatch_col_w >= 80, "6-column swatch grid fits comfortably at 1440x900 without horizontal scroll"
    assert mobile_swatch_col_w >= 64, "4-column swatch grid fits cleanly inside 375x812 mobile viewport without overflow"


def test_highlight_suppression_beige_violet_subtraction_tolerance_anchor_and_e24_snap() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    const Scanner = require("./app/static/js/resistor_scanner.js");

    function makeBuffer(w, h, bgRgb) {
      const buf = new Uint8ClampedArray(w * h * 4);
      for (let i = 0; i < w * h; i++) {
        buf[i * 4] = bgRgb[0];
        buf[i * 4 + 1] = bgRgb[1];
        buf[i * 4 + 2] = bgRgb[2];
        buf[i * 4 + 3] = 255;
      }
      return buf;
    }

    function fillRect(buf, w, h, x1, y1, rw, rh, rgb) {
      const xEnd = Math.min(w, x1 + rw);
      const yEnd = Math.min(h, y1 + rh);
      for (let y = Math.max(0, y1); y < yEnd; y++) {
        for (let x = Math.max(0, x1); x < xEnd; x++) {
          const p = (y * w + x) * 4;
          buf[p] = rgb[0];
          buf[p + 1] = rgb[1];
          buf[p + 2] = rgb[2];
          buf[p + 3] = 255;
        }
      }
    }

    // 1. Warm beige carbon body [225, 178, 112] with:
    //    - Gold placed on LEFT with SYMMETRIC ring gaps (gapLeft === gapRight === 42px), testing Gold Band-4 anchor
    //    - Warm-drifted Violet [168, 84, 98] (raw R > B! Would drift to Red/Orange/Brown without body subtraction)
    //    - Bright specular highlight stripe (V > 0.88 && S < 0.22 -> [250, 250, 252]) across the cylinder ridge
    //      plus a 2px vertical glare streak inside the first Yellow ring
    const warmBeige = [225, 178, 112];
    const strip = makeBuffer(360, 90, warmBeige);
    fillRect(strip, 360, 90, 90, 12, 14, 66, [198, 155, 44]);  // Gold on left (x=90..104, center=97)
    fillRect(strip, 360, 90, 132, 12, 14, 66, [242, 204, 18]); // Yellow (center=139, gap=42)
    fillRect(strip, 360, 90, 174, 12, 14, 66, [168, 84, 98]);  // Warm-drifted Violet on beige (center=181, gap=42)
    fillRect(strip, 360, 90, 216, 12, 14, 66, [242, 204, 18]); // Yellow (center=223, gap=42 — symmetric!)

    // Paint glossy cylinder ridge specular highlight (y=38..48, 10px of the 28px scan corridor) across entire body
    fillRect(strip, 360, 90, 40, 38, 280, 10, [250, 250, 252]);
    // Paint full-height 2px specular reflection right inside the Yellow ring (x=221..223)
    fillRect(strip, 360, 90, 221, 12, 2, 66, [252, 252, 254]);

    const scan470k = Scanner.analyzeHorizontalStripImageData(strip, 360, 90, 0.5);

    // 2. Red ring with heavy specular reflection -> must stay Red (2.2 kΩ ±5%), NEVER White
    const redGlareStrip = makeBuffer(360, 90, [215, 185, 142]);
    fillRect(redGlareStrip, 360, 90, 84, 12, 14, 66, [212, 38, 36]);   // Red
    fillRect(redGlareStrip, 360, 90, 124, 12, 14, 66, [212, 38, 36]);  // Red
    fillRect(redGlareStrip, 360, 90, 164, 12, 14, 66, [212, 38, 36]);  // Red
    fillRect(redGlareStrip, 360, 90, 224, 12, 14, 66, [201, 158, 42]); // Gold
    fillRect(redGlareStrip, 360, 90, 60, 36, 220, 12, [248, 249, 252]); // Glossy white glare across all red bands
    fillRect(redGlareStrip, 360, 90, 89, 12, 3, 66, [250, 250, 252]);   // Vertical glare inside Band 1
    const scanRed = Scanner.analyzeHorizontalStripImageData(redGlareStrip, 360, 90, 0.5);

    // 3. Uncertain intermediate value (cool-shifted Violet [96, 68, 198] close to Blue -> raw 46 -> E24 snaps to 47 = 470 kΩ)
    const snapStrip = makeBuffer(360, 90, [215, 185, 142]);
    fillRect(snapStrip, 360, 90, 84, 12, 14, 66, [242, 204, 15]);   // Yellow (4)
    fillRect(snapStrip, 360, 90, 124, 12, 14, 66, [84, 68, 202]);   // Borderline Blue/Violet (6 vs 7 -> 46 is non-E24, 47 is E24!)
    fillRect(snapStrip, 360, 90, 164, 12, 14, 66, [242, 204, 15]);  // Yellow (x10k)
    fillRect(snapStrip, 360, 90, 224, 12, 14, 66, [201, 158, 42]);  // Gold (±5%)
    const scanSnap = Scanner.analyzeHorizontalStripImageData(snapStrip, 360, 90, 0.5);

    // 4. Padded single-box crop containing bench background + silver wire leads at both ends
    //    (simulates explicit `↻ Scan` on a padded UI bounding box -> must NOT read wire lead as Grey/White 5th band!)
    const paddedStrip = makeBuffer(360, 90, [235, 239, 244]); // Bench background at outer ends
    fillRect(paddedStrip, 360, 90, 0, 38, 46, 14, [168, 174, 182]);   // Left silver wire lead
    fillRect(paddedStrip, 360, 90, 314, 38, 46, 14, [168, 174, 182]); // Right silver wire lead
    fillRect(paddedStrip, 360, 90, 46, 12, 268, 66, [215, 184, 138]); // Beige body in x=46..314
    fillRect(paddedStrip, 360, 90, 90, 12, 18, 66, [242, 204, 15]);   // Yellow
    fillRect(paddedStrip, 360, 90, 138, 12, 18, 66, [166, 86, 102]);  // Warm-drifted Violet
    fillRect(paddedStrip, 360, 90, 186, 12, 18, 66, [242, 204, 15]);  // Yellow
    fillRect(paddedStrip, 360, 90, 256, 12, 18, 66, [201, 158, 42]);  // Gold
    const scanPadded = Scanner.analyzeHorizontalStripImageData(paddedStrip, 360, 90, 0.5);

    console.log(JSON.stringify({
      isHighlightTrue: Scanner.isSpecularHighlight(250, 250, 252),
      isYellowHighlightFalse: Scanner.isSpecularHighlight(242, 204, 15),
      scan470kDetected: scan470k.detected,
      scan470kBands: scan470k.bands.slice(0, 4),
      scan470kValue: scan470k.formattedValue,
      scan470kName: scan470k.componentName,
      scanRedValue: scanRed.formattedValue,
      scanRedBands: scanRed.bands.slice(0, 4),
      scanSnapValue: scanSnap.formattedValue,
      scanSnapBands: scanSnap.bands.slice(0, 4),
      scanPaddedMode: scanPadded.bandMode,
      scanPaddedBands: scanPadded.bands.slice(0, 4),
      scanPaddedValue: scanPadded.formattedValue,
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["isHighlightTrue"] is True
    assert res["isYellowHighlightFalse"] is False
    assert res["scan470kDetected"] is True
    assert res["scan470kBands"] == ["yellow", "violet", "yellow", "gold"]
    assert res["scan470kValue"] == "470 kΩ ±5%"
    assert res["scan470kName"] == "470 kOhm Resistor"
    assert res["scanRedBands"] == ["red", "red", "red", "gold"]
    assert res["scanRedValue"] == "2.2 kΩ ±5%"
    assert res["scanSnapBands"] == ["yellow", "violet", "yellow", "gold"]
    assert res["scanSnapValue"] == "470 kΩ ±5%"
    assert res["scanPaddedMode"] == 4
    assert res["scanPaddedBands"] == ["yellow", "violet", "yellow", "gold"]
    assert res["scanPaddedValue"] == "470 kΩ ±5%"


async def test_prescan_majority_vote_e24_auto_grouping_and_color_bands_locked_on_move_resize(
    client: AsyncClient,
) -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    const fs = require("fs");
    const Scanner = require("./app/static/js/resistor_scanner.js");
    const enDict = JSON.parse(fs.readFileSync("app/locales/en.json", "utf8"));

    // 1. Pre-scan grouping + Majority Vote:
    //    7 aligned vertical resistors in a row:
    //      - 5 read 470 kΩ (Yellow-Violet-Yellow-Gold)
    //      - 1 reads 460 kΩ (Yellow-Blue-Yellow-Gold -> rounds to E24 470 kΩ)
    //      - 1 has a Band-1 glare outlier (White-Violet-Yellow-Gold = 970 kΩ, 3/4 bands match row majority)
    //    Plus 2 separate 10 kΩ resistors (Brown-Black-Orange-Gold, differs in 3/4 bands -> kept as separate group!)
    const rawDetections = [];
    for (let i = 0; i < 7; i++) {
      let bands = ["yellow", "violet", "yellow", "gold"];
      let ohms = 470000;
      let val = "470 kΩ ±5%";
      if (i === 3) {
        bands = ["yellow", "blue", "yellow", "gold"];
        ohms = 460000;
        val = "460 kΩ ±5%";
      } else if (i === 5) {
        bands = ["white", "violet", "yellow", "gold"];
        ohms = 970000;
        val = "970 kΩ ±5%";
      }
      rawDetections.push({
        xmin: +(0.04 + i * 0.09).toFixed(4),
        ymin: 0.20,
        xmax: +(0.09 + i * 0.09).toFixed(4),
        ymax: 0.72,
        vertical: true,
        bandMode: 4,
        bodyType: "carbon",
        bands,
        ohms,
        tolerance: "±5%",
        value: val,
      });
    }
    for (let j = 0; j < 2; j++) {
      rawDetections.push({
        xmin: +(0.72 + j * 0.11).toFixed(4),
        ymin: 0.20,
        xmax: +(0.78 + j * 0.11).toFixed(4),
        ymax: 0.72,
        vertical: true,
        bandMode: 4,
        bodyType: "carbon",
        bands: ["brown", "black", "orange", "gold"],
        ohms: 10000,
        tolerance: "±5%",
        value: "10 kΩ ±5%",
      });
    }

    const grouped = Scanner.groupPreScannedResistors(rawDetections, "en");

    // 2. Verify color_bands_locked behavior in footprintPicker on Move/Resize, + Draw Box, Split 1 Part, and ↻ Scan
    const registered = {};
    global.BeakerResistorScanner = Scanner;
    global.window = {
      BEAKER_I18N: enDict,
      BeakerResistorScanner: Scanner,
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => {},
    };
    global.document = {
      documentElement: { getAttribute: (k) => (k === "lang" ? "en" : null) },
      addEventListener: () => {},
      removeEventListener: () => {},
      getElementById: () => null,
    };
    global.localStorage = {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    };
    global.Alpine = {
      data: (name, fn) => { registered[name] = fn; },
    };

    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    eval(code);
    const m = code.match(/document\.addEventListener\("alpine:init",\s*\(\)\s*=>\s*\{([\s\S]*)\}\);\s*$/);
    if (m) { eval(m[1]); }

    let scanCallCount = 0;
    Scanner.scanResistorBoxCrop = () => {
      scanCallCount++;
      return {
        detected: true,
        bandMode: 4,
        bodyType: "carbon",
        bands: ["red", "red", "red", "gold", "brown"],
        vertical: true,
      };
    };

    const initItems = grouped.map((g, idx) => ({
      uid: `grp-${idx}`,
      included: true,
      name: g.name,
      mpn: "",
      quantity: g.quantity,
      categoryPath: "Electronics > Resistors",
      isNewCategory: false,
      approveNewCategory: true,
      storageLocationId: "",
      footprint: g.footprint,
      imageUrl: "",
      library: "Resistor_THT",
      description: g.description,
      value: g.value,
      package: "Axial",
      componentClass: "resistor",
      resistorBandMode: g.bandMode,
      resistorBodyType: g.bodyType,
      resistorBands: g.bands,
      color_bands_locked: false,
      boxes: g.boxes.map((b, bIdx) => ({
        id: `box-${idx}-${bIdx}`,
        x: b.xmin,
        y: b.ymin,
        w: +(b.xmax - b.xmin).toFixed(4),
        h: +(b.ymax - b.ymin).toFixed(4),
      })),
    }));

    const inst = registered.footprintPicker(Scanner.DEFAULT_AXIAL_FOOTPRINT, "", initItems.length);
    inst.$el = {
      dataset: {
        jobId: "job-lock-test",
        userId: "1",
        stagedImage: "",
        inspectorItems: JSON.stringify(initItems),
        detections: "[]",
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    inst.$refs = {};
    inst.$nextTick = (cb) => cb();
    inst.lookupForIndex = () => {};
    inst.renderMacroCrop = () => {};
    inst.init();
    inst.macroSourceImg = { naturalWidth: 800, naturalHeight: 500 };
    inst.macroImageLoaded = true;

    // A) Initially unlocked: Move/Resize triggers auto-scan
    const initialLocked = inst.isColorBandsLocked(0, 0);
    inst.updateInspectorBoxRect(0, 0, { x: 0.05, y: 0.21, w: 0.05, h: 0.50 });
    inst.commitInspectorBoxTransform(0, 0);
    const scansAfterUnlockedMove = scanCallCount;

    // B) Manual band click locks item #0 -> Move/Resize must NOT overwrite manual 470 kΩ ±5%
    inst.setResistorActiveSlot(0, 0);
    inst.pickResistorBandColor(0, "yellow");
    inst.pickResistorBandColor(0, "violet");
    inst.pickResistorBandColor(0, "yellow");
    const lockedAfterPick = inst.isColorBandsLocked(0, 0);
    const valAfterPick = inst.items[0].value;

    inst.updateInspectorBoxRect(0, 0, { x: 0.06, y: 0.22, w: 0.06, h: 0.52 });
    inst.commitInspectorBoxTransform(0, 0);
    const scansAfterLockedMove = scanCallCount;
    const valPreservedAfterMove = inst.items[0].value;

    // C) Check 4/5 Bands toggle, Flip, and Apply to all also set color_bands_locked = true
    inst.setColorBandsLocked(1, false);
    inst.flipResistorBands(1);
    const lockedAfterFlip = inst.isColorBandsLocked(1, 0);

    inst.setColorBandsLocked(1, false);
    inst.setResistorMode(1, 5);
    const lockedAfterModeSwitch = inst.isColorBandsLocked(1, 0);

    inst.setColorBandsLocked(1, false);
    inst.applyToAllResistors(0);
    const lockedAfterApplyAll = inst.isColorBandsLocked(1, 0);

    // D) + Draw Box creates unlocked box and runs auto-scan immediately
    const scansBeforeDraw = scanCallCount;
    inst.commitDrawnBox({ x: 0.85, y: 0.25, w: 0.06, h: 0.45 });
    const drawnIdx = inst.items.length - 1;
    const scansAfterDraw = scanCallCount;
    const drawnLocked = inst.isColorBandsLocked(drawnIdx, 0);

    // E) Split 1 Part on group #0 detaches 1 part cleanly (7 -> 6)
    inst.selectItem(0);
    const qtyBeforeSplit = inst.items[0].quantity;
    inst.splitActiveBox();
    const qtyAfterSplit = inst.items[0].quantity;

    // F) Explicit click on ↻ Scan (rescanResistorCrop) overrides color_bands_locked
    const scansBeforeExplicitRescan = scanCallCount;
    inst.rescanResistorCrop(0);
    const scansAfterExplicitRescan = scanCallCount;
    const valAfterExplicitRescan = inst.items[0].value;

    console.log(JSON.stringify({
      groupCount: grouped.length,
      g0Name: grouped[0].name,
      g0Value: grouped[0].value,
      g0Qty: grouped[0].quantity,
      g0Boxes: grouped[0].boxes.length,
      g0Bands: grouped[0].bands,
      g1Name: grouped[1].name,
      g1Qty: grouped[1].quantity,
      initialLocked,
      scansAfterUnlockedMove,
      lockedAfterPick,
      valAfterPick,
      scansAfterLockedMove,
      valPreservedAfterMove,
      lockedAfterFlip,
      lockedAfterModeSwitch,
      lockedAfterApplyAll,
      drawnTriggeredScan: scansAfterDraw > scansBeforeDraw,
      drawnLocked,
      qtyBeforeSplit,
      qtyAfterSplit,
      explicitRescanRan: scansAfterExplicitRescan > scansBeforeExplicitRescan,
      valAfterExplicitRescan,
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["groupCount"] == 2
    assert res["g0Name"] == "470 kOhm Resistor"
    assert res["g0Value"] == "470 kΩ ±5%"
    assert res["g0Qty"] == 7
    assert res["g0Boxes"] == 7
    assert res["g0Bands"] == ["yellow", "violet", "yellow", "gold"]
    assert res["g1Name"] == "10 kOhm Resistor"
    assert res["g1Qty"] == 2

    assert res["initialLocked"] is False
    assert res["scansAfterUnlockedMove"] == 1
    assert res["lockedAfterPick"] is True
    assert res["valAfterPick"] == "470 kΩ ±5%"
    assert res["scansAfterLockedMove"] == 1, "Move/Resize must NOT rescan when color_bands_locked === true"
    assert res["valPreservedAfterMove"] == "470 kΩ ±5%"
    assert res["lockedAfterFlip"] is True
    assert res["lockedAfterModeSwitch"] is True
    assert res["lockedAfterApplyAll"] is True
    assert res["drawnTriggeredScan"] is True
    assert res["drawnLocked"] is False
    assert res["qtyBeforeSplit"] == 7
    assert res["qtyAfterSplit"] == 6
    assert res["explicitRescanRan"] is True
    assert res["valAfterExplicitRescan"] == "2.2 kΩ ±5%"

    # Verify backend _build_prescan_resistor_outcome renders grouped chip #1 470 kOhm Resistor (7x)
    grouped_payload = [
        {
            "xmin": 0.04,
            "ymin": 0.20,
            "xmax": 0.09,
            "ymax": 0.72,
            "quantity": 7,
            "boxes": [
                {
                    "xmin": round(0.04 + i * 0.09, 4),
                    "ymin": 0.20,
                    "xmax": round(0.09 + i * 0.09, 4),
                    "ymax": 0.72,
                }
                for i in range(7)
            ],
            "bandMode": 4,
            "bodyType": "carbon",
            "bands": ["yellow", "violet", "yellow", "gold"],
            "ohms": 470000,
            "e24Ohms": 470000,
            "tolerance": "±5%",
            "value": "470 kΩ ±5%",
            "name": "470 kOhm Resistor",
            "description": "Through-Hole Carbon Film Resistor, 470 kΩ ±5% (Axial)",
            "package": "Axial",
            "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
            "componentClass": "resistor",
        }
    ]
    resp = await client.post(
        "/items/capture/jobs",
        data={
            "prompt_text": "",
            "prescan_resistors_json": json.dumps(grouped_payload),
            "prescan_only": "true",
        },
        files={"upload_image": ("grouped_7_resistors.png", _make_png_bytes(), "image/png")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    html = resp.text
    import html as html_lib

    unescaped_html = html_lib.unescape(html)
    assert "470 kOhm Resistor" in unescaped_html
    assert "(7x)" in unescaped_html
    assert "inspector-split-part-btn" in unescaped_html
    assert "inspector-delete-box-btn" in unescaped_html
    assert '"color_bands_locked": false' in unescaped_html


async def test_delete_active_box_toolbar_shortcut_and_10_of_10_taped_resistors_completeness(
    client: AsyncClient,
) -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    const fs = require("fs");
    const Scanner = require("./app/static/js/resistor_scanner.js");
    const enDict = JSON.parse(fs.readFileSync("app/locales/en.json", "utf8"));

    function makeBuffer(w, h, bgRgb) {
      const buf = new Uint8ClampedArray(w * h * 4);
      for (let i = 0; i < w * h; i++) {
        buf[i * 4] = bgRgb[0];
        buf[i * 4 + 1] = bgRgb[1];
        buf[i * 4 + 2] = bgRgb[2];
        buf[i * 4 + 3] = 255;
      }
      return buf;
    }

    function fillRect(buf, w, h, x1, y1, rw, rh, rgb) {
      const xEnd = Math.min(w, x1 + rw);
      const yEnd = Math.min(h, y1 + rh);
      for (let y = Math.max(0, y1); y < yEnd; y++) {
        for (let x = Math.max(0, x1); x < xEnd; x++) {
          const p = (y * w + x) * 4;
          buf[p] = rgb[0];
          buf[p + 1] = rgb[1];
          buf[p + 2] = rgb[2];
          buf[p + 3] = 255;
        }
      }
    }

    // Minimal canvas mock so preScanImageElement + locateAllResistorBodies + scanResistorBoxCrop run end-to-end in Node
    function makeMockCanvas(w, h, existingBuf = null) {
      let cw = w || 1;
      let ch = h || 1;
      let buf = existingBuf ? new Uint8ClampedArray(existingBuf) : new Uint8ClampedArray(cw * ch * 4);
      let rotRad = 0;
      let tx = 0, ty = 0;

      const ctx = {
        strokeStyle: "",
        fillStyle: "",
        lineWidth: 1,
        save() {},
        restore() { rotRad = 0; tx = 0; ty = 0; },
        translate(dx, dy) { tx += dx; ty += dy; },
        rotate(rad) { rotRad = rad; },
        strokeRect() {},
        fillRect() {},
        getImageData(gx, gy, gw, gh) {
          if (gx === 0 && gy === 0 && gw === cw && gh === ch) {
            return { data: buf, width: cw, height: ch };
          }
          const out = new Uint8ClampedArray(gw * gh * 4);
          for (let y = 0; y < gh; y++) {
            for (let x = 0; x < gw; x++) {
              const sx = Math.min(cw - 1, Math.max(0, gx + x));
              const sy = Math.min(ch - 1, Math.max(0, gy + y));
              const sp = (sy * cw + sx) * 4;
              const dp = (y * gw + x) * 4;
              out[dp] = buf[sp];
              out[dp + 1] = buf[sp + 1];
              out[dp + 2] = buf[sp + 2];
              out[dp + 3] = buf[sp + 3];
            }
          }
          return { data: out, width: gw, height: gh };
        },
        drawImage(src, ...args) {
          const srcW = src.naturalWidth || src.width;
          const srcH = src.naturalHeight || src.height;
          const srcBuf = src._buf;
          let sx = 0, sy = 0, sw = srcW, sh = srcH, dx = 0, dy = 0, dw = cw, dh = ch;
          if (args.length === 2) {
            [dx, dy] = args;
          } else if (args.length === 4) {
            [dx, dy, dw, dh] = args;
          } else if (args.length === 8) {
            [sx, sy, sw, sh, dx, dy, dw, dh] = args;
          }
          if (Math.abs(rotRad + Math.PI / 2) < 0.01) {
            // -90 deg rotation around (tx, ty): vertical crop mapped horizontally onto cw x ch
            for (let oy = 0; oy < ch; oy++) {
              for (let ox = 0; ox < cw; ox++) {
                const u = ox / Math.max(1, cw); // along vertical crop height (top -> bottom)
                const v = oy / Math.max(1, ch); // along vertical crop width (left -> right)
                const px = Math.min(srcW - 1, Math.max(0, Math.floor(sx + v * sw)));
                const py = Math.min(srcH - 1, Math.max(0, Math.floor(sy + (1 - u) * sh)));
                const sp = (py * srcW + px) * 4;
                const dp = (oy * cw + ox) * 4;
                buf[dp] = srcBuf[sp];
                buf[dp + 1] = srcBuf[sp + 1];
                buf[dp + 2] = srcBuf[sp + 2];
                buf[dp + 3] = srcBuf[sp + 3];
              }
            }
          } else {
            for (let oy = 0; oy < Math.round(dh); oy++) {
              for (let ox = 0; ox < Math.round(dw); ox++) {
                const txPx = Math.round(dx) + ox;
                const tyPx = Math.round(dy) + oy;
                if (txPx < 0 || txPx >= cw || tyPx < 0 || tyPx >= ch) continue;
                const px = Math.min(srcW - 1, Math.max(0, Math.floor(sx + (ox / Math.max(1, dw)) * sw)));
                const py = Math.min(srcH - 1, Math.max(0, Math.floor(sy + (oy / Math.max(1, dh)) * sh)));
                const sp = (py * srcW + px) * 4;
                const dp = (tyPx * cw + txPx) * 4;
                buf[dp] = srcBuf[sp];
                buf[dp + 1] = srcBuf[sp + 1];
                buf[dp + 2] = srcBuf[sp + 2];
                buf[dp + 3] = srcBuf[sp + 3];
              }
            }
          }
        },
      };

      const canvasObj = {
        get width() { return cw; },
        set width(val) { cw = val; buf = new Uint8ClampedArray(cw * ch * 4); },
        get height() { return ch; },
        set height(val) { ch = val; buf = new Uint8ClampedArray(cw * ch * 4); },
        get _buf() { return buf; },
        getContext: () => ctx,
      };
      return canvasObj;
    }

    // -----------------------------------------------------------------------
    // 1A) 10 Vertical Taped Resistors (420x240) with:
    //     - Warm beige paper tape strips on top & bottom wire ends
    //     - Full-width bright white specular glare across middle of #2 & #6 (splits body without closing!)
    //     - Washed-out low-saturation bodies on #0 (step before row), #4 (internal gap), and #9 (step after row)
    //       that fail strict Stage-0 thresholds and require Pitch-Interpolation (Δx)
    // -----------------------------------------------------------------------
    const vW = 420, vH = 240;
    const vBuf = makeBuffer(vW, vH, [236, 240, 245]);
    // Paper carrier tape at top & bottom of leads (must NOT bloat body bounding boxes!)
    fillRect(vBuf, vW, vH, 10, 6, 400, 12, [212, 186, 146]);
    fillRect(vBuf, vW, vH, 10, 222, 400, 12, [212, 186, 146]);

    for (let i = 0; i < 10; i++) {
      const rx = 20 + i * 39; // Δx = 39 px across 10 vertical resistors
      const ry = 74;
      const rw = 18;
      const rh = 90;
      // Silver wire leads
      fillRect(vBuf, vW, vH, rx + 7, 18, 3, 56, [172, 178, 185]);
      fillRect(vBuf, vW, vH, rx + 7, 164, 3, 58, [172, 178, 185]);

      const isWashedOut = i === 0 || i === 4 || i === 9;
      // Strict mask needs r > b + 15 && s > 0.18; washed-out uses r - b = 11, s ≈ 0.11!
      const bodyCol = isWashedOut ? [214, 206, 193] : [214, 182, 138];
      fillRect(vBuf, vW, vH, rx, ry, rw, rh, bodyCol);

      // 4 bands (Yellow - Violet - Red - Gold = 4.7 kΩ ±5%), slightly faded on washed-out parts
      const cYellow = isWashedOut ? [226, 206, 120] : [242, 204, 15];
      const cViolet = isWashedOut ? [155, 118, 172] : [128, 42, 168];
      const cRed = isWashedOut ? [205, 115, 115] : [215, 34, 34];
      const cGold = isWashedOut ? [196, 172, 112] : [201, 158, 42];
      fillRect(vBuf, vW, vH, rx, ry + 14, rw, 7, cYellow);
      fillRect(vBuf, vW, vH, rx, ry + 29, rw, 7, cViolet);
      fillRect(vBuf, vW, vH, rx, ry + 44, rw, 7, cRed);
      fillRect(vBuf, vW, vH, rx, ry + 68, rw, 7, cGold);

      // Bright central specular glare highlight cutting all the way across body on #2 and #6!
      if (i === 2 || i === 6) {
        fillRect(vBuf, vW, vH, rx, ry + 37, rw, 7, [250, 251, 253]);
      }
    }

    // -----------------------------------------------------------------------
    // 1B) 10 Horizontal Taped Resistors (260x420) stacked vertically with Δy = 38 px:
    //     - Blue 5-band metal-film bodies (Brown-Black-Black-Red-Brown = 10 kΩ ±1%, note TWO Black bands!)
    //     - Specular glare across middle of #3 & #7
    //     - Glare-washed low-saturation blue bodies on #5 (gap) & #9 (step after row)
    // -----------------------------------------------------------------------
    const hW = 260, hH = 420;
    const hBuf = makeBuffer(hW, hH, [236, 240, 245]);
    fillRect(hBuf, hW, hH, 6, 12, 12, 396, [212, 186, 146]);
    fillRect(hBuf, hW, hH, 242, 12, 12, 396, [212, 186, 146]);

    for (let i = 0; i < 10; i++) {
      const rx = 82;
      const ry = 22 + i * 38;
      const rw = 94;
      const rh = 18;
      fillRect(hBuf, hW, hH, 18, ry + 7, 64, 3, [172, 178, 185]);
      fillRect(hBuf, hW, hH, 176, ry + 7, 66, 3, [172, 178, 185]);

      const isWashedOut = i === 5 || i === 9;
      // Strict blue mask needs b > r + 15 && s > 0.22; washed-out uses b - r = 11, s ≈ 0.13!
      const bodyCol = isWashedOut ? [184, 196, 206] : [68, 158, 218];
      fillRect(hBuf, hW, hH, rx, ry, rw, rh, bodyCol);

      const cBrown = isWashedOut ? [146, 114, 92] : [124, 63, 28];
      const cBlack = isWashedOut ? [64, 66, 70] : [20, 20, 22];
      const cRed = isWashedOut ? [198, 108, 108] : [215, 32, 32];
      fillRect(hBuf, hW, hH, rx + 14, ry, 6, rh, cBrown);
      fillRect(hBuf, hW, hH, rx + 27, ry, 6, rh, cBlack);
      fillRect(hBuf, hW, hH, rx + 40, ry, 6, rh, cBlack);
      fillRect(hBuf, hW, hH, rx + 53, ry, 6, rh, cRed);
      fillRect(hBuf, hW, hH, rx + 74, ry, 6, rh, cBrown);

      if (i === 3 || i === 7) {
        fillRect(hBuf, hW, hH, rx + 46, ry, 7, rh, [250, 251, 253]);
      }
    }

    const registered = {};
    global.BeakerResistorScanner = Scanner;
    global.window = {
      BEAKER_I18N: enDict,
      BeakerResistorScanner: Scanner,
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => {},
    };
    global.document = {
      documentElement: { getAttribute: (k) => (k === "lang" ? "en" : null) },
      createElement: (tag) => (tag === "canvas" ? makeMockCanvas(16, 16) : {}),
      addEventListener: () => {},
      removeEventListener: () => {},
      getElementById: () => null,
    };
    global.localStorage = {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    };
    global.Alpine = {
      data: (name, fn) => { registered[name] = fn; },
    };

    // Re-load scanner with document.createElement("canvas") bound so preScanImageElement works end-to-end
    delete require.cache[require.resolve("./app/static/js/resistor_scanner.js")];
    const LiveScanner = require("./app/static/js/resistor_scanner.js");
    global.BeakerResistorScanner = LiveScanner;
    global.window.BeakerResistorScanner = LiveScanner;

    const vClusters = LiveScanner.locateResistorBodiesInRgba(vBuf, vW, vH, vW, vH);
    const vSource = { naturalWidth: vW, naturalHeight: vH, width: vW, height: vH, _buf: vBuf };
    const vGrouped = LiveScanner.preScanImageElement(vSource, "en");

    const hClusters = LiveScanner.locateResistorBodiesInRgba(hBuf, hW, hH, hW, hH);
    const hSource = { naturalWidth: hW, naturalHeight: hH, width: hW, height: hH, _buf: hBuf };
    const hGrouped = LiveScanner.preScanImageElement(hSource, "en");

    // Verify boxes stay tight around resistor bodies (never bleeding into paper tape at y<=18 / y>=222 or x<=18 / x>=242)
    const vBoxesTight = vClusters.every(
      (c) => c.y1 >= 60 && c.y2 <= 178 && (c.x2 - c.x1) >= 10 && (c.x2 - c.x1) <= 24
    );
    const vOrderedX = vClusters.every((c, idx) => idx === 0 || c.x1 > vClusters[idx - 1].x1);

    const hBoxesTight = hClusters.every(
      (c) => c.x1 >= 68 && c.x2 <= 190 && (c.y2 - c.y1) >= 10 && (c.y2 - c.y1) <= 24
    );
    const hOrderedY = hClusters.every((c, idx) => idx === 0 || c.y1 > hClusters[idx - 1].y1);

    // -----------------------------------------------------------------------
    // 2) Test Delete Box (Button + Delete / Backspace shortcut) in footprintPicker:
    //    - Multi-box group (boxes.length > 1): deletes ONLY activeBoxIndex, updates quantity = boxes.length,
    //      clamps activeBoxIndex safely to next remaining box
    //    - Input guard: Delete / Backspace inside <input>/<textarea>/<select> does NOT delete box
    //    - Single-box item (boxes.length <= 1): excludes item (like Ignore Part) and selects next active item
    // -----------------------------------------------------------------------
    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    eval(code);
    const m = code.match(/document\.addEventListener\("alpine:init",\s*\(\)\s*=>\s*\{([\s\S]*)\}\);\s*$/);
    if (m) { eval(m[1]); }

    const testItems = [
      {
        uid: "grp-multi",
        included: true,
        name: "4.7 kOhm Resistor",
        quantity: 4,
        categoryPath: "Electronics > Resistors",
        footprint: LiveScanner.DEFAULT_AXIAL_FOOTPRINT,
        value: "4.7 kΩ ±5%",
        package: "Axial",
        componentClass: "resistor",
        boxes: [
          { id: "b0", x: 0.05, y: 0.2, w: 0.05, h: 0.4 },
          { id: "b1", x: 0.15, y: 0.2, w: 0.05, h: 0.4 },
          { id: "b2", x: 0.25, y: 0.2, w: 0.05, h: 0.4 },
          { id: "b3", x: 0.35, y: 0.2, w: 0.05, h: 0.4 },
        ],
      },
      {
        uid: "single-a",
        included: true,
        name: "NE555P Timer",
        quantity: 1,
        categoryPath: "Electronics > Integrated Circuits",
        footprint: "",
        value: "",
        package: "DIP-8",
        componentClass: "ic",
        boxes: [{ id: "s1", x: 0.55, y: 0.3, w: 0.12, h: 0.25 }],
      },
      {
        uid: "single-b",
        included: true,
        name: "100 nF Capacitor",
        quantity: 1,
        categoryPath: "Electronics > Capacitors",
        footprint: "",
        value: "100 nF",
        package: "THT",
        componentClass: "capacitor",
        boxes: [{ id: "s2", x: 0.75, y: 0.3, w: 0.10, h: 0.22 }],
      },
    ];

    const inst = registered.footprintPicker("", "", testItems.length);
    inst.$el = {
      dataset: {
        jobId: "job-del-box",
        userId: "1",
        stagedImage: "",
        inspectorItems: JSON.stringify(testItems),
        detections: "[]",
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    inst.$refs = {};
    inst.$nextTick = (cb) => cb();
    inst.lookupForIndex = () => {};
    inst.renderMacroCrop = () => {};
    inst.init();

    // Multi-box: select Box 2/4 (index 1: id="b1") and click Delete Box
    inst.selectBoxOnStage(0, 1);
    const hasActiveBefore = inst.hasActiveBox(0);
    inst.deleteActiveBox();
    const afterDel1Ids = inst.items[0].boxes.map((b) => b.id);
    const afterDel1Qty = inst.items[0].quantity;
    const afterDel1Cursor = inst.activeBoxIndexFor(0); // should be 1 (now "b2")

    // Keyboard guard: pressing Backspace inside <input> must NOT delete any box
    inst.onInspectorKeydown({
      key: "Backspace",
      target: { tagName: "INPUT" },
      preventDefault: () => {},
    });
    const qtyAfterInputBackspace = inst.items[0].quantity;

    // Select last box in group (index 2: "b3") and press Delete key outside form fields
    inst.selectBoxOnStage(0, 2);
    let preventedDelete = false;
    inst.onInspectorKeydown({
      key: "Delete",
      target: { tagName: "DIV" },
      preventDefault: () => { preventedDelete = true; },
    });
    const afterDelLastIds = inst.items[0].boxes.map((b) => b.id);
    const afterDelLastQty = inst.items[0].quantity;
    const afterDelLastCursor = inst.activeBoxIndexFor(0); // safely clamped to 1 ("b2")

    // Single-box item #1 ("NE555P Timer"): hasActiveBox is true, Backspace excludes #1 and advances to #2
    inst.selectItem(1);
    const singleHasActiveBox = inst.hasActiveBox(1);
    let preventedBackspace = false;
    inst.onInspectorKeydown({
      key: "Backspace",
      target: { tagName: "BODY" },
      preventDefault: () => { preventedBackspace = true; },
    });
    const item1IncludedAfterDel = inst.isIncluded(1);
    const activeIndexAfterSingleDel = inst.currentIndex;
    const selectedCountAfterSingleDel = inst.selectedBatchCount;

    console.log(JSON.stringify({
      vClusterCount: vClusters.length,
      vBoxesTight,
      vOrderedX,
      vGroupCount: vGrouped.length,
      vGroupQty: vGrouped[0] ? vGrouped[0].quantity : 0,
      vGroupBoxes: vGrouped[0] ? vGrouped[0].boxes.length : 0,
      vGroupValue: vGrouped[0] ? vGrouped[0].value : "",
      hClusterCount: hClusters.length,
      hBoxesTight,
      hOrderedY,
      hGroupCount: hGrouped.length,
      hGroupQty: hGrouped[0] ? hGrouped[0].quantity : 0,
      hGroupBoxes: hGrouped[0] ? hGrouped[0].boxes.length : 0,
      hGroupValue: hGrouped[0] ? hGrouped[0].value : "",
      hasActiveBefore,
      afterDel1Ids,
      afterDel1Qty,
      afterDel1Cursor,
      qtyAfterInputBackspace,
      preventedDelete,
      afterDelLastIds,
      afterDelLastQty,
      afterDelLastCursor,
      singleHasActiveBox,
      preventedBackspace,
      item1IncludedAfterDel,
      activeIndexAfterSingleDel,
      selectedCountAfterSingleDel,
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())

    # 10/10 vertical taped resistors (with central glare + washed-out gap & edge parts)
    assert res["vClusterCount"] == 10
    assert res["vBoxesTight"] is True
    assert res["vOrderedX"] is True
    assert res["vGroupCount"] == 1
    assert res["vGroupQty"] == 10
    assert res["vGroupBoxes"] == 10
    assert res["vGroupValue"] == "4.7 kΩ ±5%"

    # 10/10 horizontal taped resistors (with central glare + black rings + washed-out gap & edge parts)
    assert res["hClusterCount"] == 10
    assert res["hBoxesTight"] is True
    assert res["hOrderedY"] is True
    assert res["hGroupCount"] == 1
    assert res["hGroupQty"] == 10
    assert res["hGroupBoxes"] == 10
    assert res["hGroupValue"] == "10 kΩ ±1%"

    # Delete Box (Multi-box + Single-box + Keyboard Delete/Backspace + Input guard)
    assert res["hasActiveBefore"] is True
    assert res["afterDel1Ids"] == ["b0", "b2", "b3"]
    assert res["afterDel1Qty"] == 3
    assert res["afterDel1Cursor"] == 1
    assert res["qtyAfterInputBackspace"] == 3
    assert res["preventedDelete"] is True
    assert res["afterDelLastIds"] == ["b0", "b2"]
    assert res["afterDelLastQty"] == 2
    assert res["afterDelLastCursor"] == 1
    assert res["singleHasActiveBox"] is True
    assert res["preventedBackspace"] is True
    assert res["item1IncludedAfterDel"] is False
    assert res["activeIndexAfterSingleDel"] == 2
    assert res["selectedCountAfterSingleDel"] == 2


def test_row_majority_body_color_and_band_count_prevents_5band_metal_glare_flip() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    const Scanner = require("./app/static/js/resistor_scanner.js");

    function makeBuffer(w, h, bgRgb) {
      const buf = new Uint8ClampedArray(w * h * 4);
      for (let i = 0; i < w * h; i++) {
        buf[i * 4] = bgRgb[0];
        buf[i * 4 + 1] = bgRgb[1];
        buf[i * 4 + 2] = bgRgb[2];
        buf[i * 4 + 3] = 255;
      }
      return buf;
    }

    function fillRect(buf, w, h, x1, y1, rw, rh, rgb) {
      const xEnd = Math.min(w, Math.max(0, x1 + rw));
      const yEnd = Math.min(h, Math.max(0, y1 + rh));
      for (let y = Math.max(0, y1); y < yEnd; y++) {
        for (let x = Math.max(0, x1); x < xEnd; x++) {
          const idx = (y * w + x) * 4;
          buf[idx] = rgb[0];
          buf[idx + 1] = rgb[1];
          buf[idx + 2] = rgb[2];
          buf[idx + 3] = 255;
        }
      }
    }

    function sampleBilinear(srcBuf, sw, sh, sx, sy) {
      const cx = Math.max(0, Math.min(sw - 1, Math.round(sx)));
      const cy = Math.max(0, Math.min(sh - 1, Math.round(sy)));
      const idx = (cy * sw + cx) * 4;
      return [srcBuf[idx], srcBuf[idx + 1], srcBuf[idx + 2], srcBuf[idx + 3]];
    }

    function makeMockCanvas(initW, initH) {
      const canvas = {
        width: initW || 16,
        height: initH || 16,
        _buf: new Uint8ClampedArray((initW || 16) * (initH || 16) * 4),
        _rot90CCW: false,
        _tx: 0,
        _ty: 0,
        getContext() {
          const self = this;
          return {
            strokeStyle: "",
            fillStyle: "",
            lineWidth: 1,
            save() {},
            restore() {
              self._rot90CCW = false;
              self._tx = 0;
              self._ty = 0;
            },
            translate(tx, ty) {
              self._tx = tx;
              self._ty = ty;
            },
            rotate(rad) {
              if (Math.abs(rad + Math.PI / 2) < 0.05) self._rot90CCW = true;
            },
            strokeRect() {},
            fillRect() {},
            drawImage(src) {
              const sw = src.naturalWidth || src.width;
              const sh = src.naturalHeight || src.height;
              const sBuf = src._buf;
              if (!sBuf) return;
              if (self._buf.length !== self.width * self.height * 4) {
                self._buf = new Uint8ClampedArray(self.width * self.height * 4);
              }
              let sx = 0, sy = 0, sWidth = sw, sHeight = sh;
              let dx = 0, dy = 0, dWidth = self.width, dHeight = self.height;
              if (arguments.length === 5) {
                dx = arguments[1]; dy = arguments[2]; dWidth = arguments[3]; dHeight = arguments[4];
              } else if (arguments.length === 9) {
                sx = arguments[1]; sy = arguments[2]; sWidth = arguments[3]; sHeight = arguments[4];
                dx = arguments[5]; dy = arguments[6]; dWidth = arguments[7]; dHeight = arguments[8];
              }
              if (!self._rot90CCW) {
                for (let y = 0; y < self.height; y++) {
                  const v = (y - dy + 0.5) / Math.max(1, dHeight);
                  if (v < 0 || v > 1) continue;
                  const srcY = sy + v * sHeight;
                  for (let x = 0; x < self.width; x++) {
                    const u = (x - dx + 0.5) / Math.max(1, dWidth);
                    if (u < 0 || u > 1) continue;
                    const srcX = sx + u * sWidth;
                    const rgba = sampleBilinear(sBuf, sw, sh, srcX, srcY);
                    const o = (y * self.width + x) * 4;
                    self._buf[o] = rgba[0];
                    self._buf[o + 1] = rgba[1];
                    self._buf[o + 2] = rgba[2];
                    self._buf[o + 3] = rgba[3];
                  }
                }
              } else {
                for (let cy = 0; cy < self.height; cy++) {
                  for (let cx = 0; cx < self.width; cx++) {
                    const lx = -(cy - self._ty);
                    const ly = cx - self._tx;
                    const u = (lx - dx + 0.5) / Math.max(1, dWidth);
                    const v = (ly - dy + 0.5) / Math.max(1, dHeight);
                    if (u < 0 || u > 1 || v < 0 || v > 1) continue;
                    const srcX = sx + u * sWidth;
                    const srcY = sy + v * sHeight;
                    const rgba = sampleBilinear(sBuf, sw, sh, srcX, srcY);
                    const o = (cy * self.width + cx) * 4;
                    self._buf[o] = rgba[0];
                    self._buf[o + 1] = rgba[1];
                    self._buf[o + 2] = rgba[2];
                    self._buf[o + 3] = rgba[3];
                  }
                }
              }
            },
            getImageData(x, y, gw, gh) {
              if (self._buf.length !== self.width * self.height * 4) {
                self._buf = new Uint8ClampedArray(self.width * self.height * 4);
              }
              return { data: self._buf, width: gw, height: gh };
            },
          };
        },
      };
      return canvas;
    }

    global.window = {};
    global.document = {
      documentElement: { getAttribute: (k) => (k === "lang" ? "en" : null) },
      createElement: (tag) => (tag === "canvas" ? makeMockCanvas(16, 16) : {}),
    };
    delete require.cache[require.resolve("./app/static/js/resistor_scanner.js")];
    const LiveScanner = require("./app/static/js/resistor_scanner.js");

    // 1) 6 Vertical Taped Beige (Carbon, 4-band) 4.7 kΩ resistors where:
    //    - #1 has an extra specular/tinted 5th artifact stripe (which alone would trigger 5-band Metal!)
    //    - #4 has a cool bluish reflection wash across its central body (which alone would trigger isBlueBody -> 5-band Metal!)
    const vW = 280, vH = 240;
    const vBuf = makeBuffer(vW, vH, [238, 241, 245]);
    fillRect(vBuf, vW, vH, 10, 6, 260, 12, [212, 186, 146]);
    fillRect(vBuf, vW, vH, 10, 222, 260, 12, [212, 186, 146]);

    for (let i = 0; i < 6; i++) {
      const rx = 24 + i * 42;
      const ry = 74;
      const rw = 18;
      const rh = 92;
      fillRect(vBuf, vW, vH, rx + 7, 18, 3, 56, [172, 178, 185]);
      fillRect(vBuf, vW, vH, rx + 7, 166, 3, 56, [172, 178, 185]);

      // #4 gets a cool reflection tint on the central core while keeping resistor contour
      const bodyRgb = i === 4 ? [142, 158, 176] : [215, 184, 138];
      fillRect(vBuf, vW, vH, rx, ry, rw, rh, bodyRgb);

      // 4 real bands: Yellow - Violet - Red - Gold (4.7 kΩ ±5%)
      fillRect(vBuf, vW, vH, rx, ry + 14, rw, 7, [238, 198, 24]);
      fillRect(vBuf, vW, vH, rx, ry + 29, rw, 7, [138, 48, 212]);
      fillRect(vBuf, vW, vH, rx, ry + 44, rw, 7, [216, 36, 36]);
      fillRect(vBuf, vW, vH, rx, ry + 68, rw, 7, [196, 152, 42]);

      // #1 gets an extra reflection artifact stripe at ry + 56 (5th segment on beige body!)
      if (i === 1) {
        fillRect(vBuf, vW, vH, rx, ry + 56, rw, 5, [232, 236, 246]);
      }
    }

    const vSource = { naturalWidth: vW, naturalHeight: vH, width: vW, height: vH, _buf: vBuf };
    // Verify that #1 or #4 in isolation WOULD have flipped to 5-band metal without row majority vote
    const isolatedBox1 = LiveScanner.scanResistorBoxCrop(
      vSource,
      { x: (24 + 1 * 42) / vW, y: 74 / vH, w: 18 / vW, h: 92 / vH },
      { vertical: true, refineBody: false, locale: "en" }
    );
    const isolatedBox4 = LiveScanner.scanResistorBoxCrop(
      vSource,
      { x: (24 + 4 * 42) / vW, y: 74 / vH, w: 18 / vW, h: 92 / vH },
      { vertical: true, refineBody: false, locale: "en" }
    );

    const rawPreScan = LiveScanner.preScanImageElement(vSource, "en", { groupByValue: false });
    const groupedPreScan = LiveScanner.preScanImageElement(vSource, "en", { groupByValue: true });

    // 2) Direct groupPreScannedResistors test with 2 reflection-flipped 5-band "metal" outliers in a 6-part Beige row
    const mixedRow = [
      { xmin: 0.05, ymin: 0.2, xmax: 0.11, ymax: 0.72, vertical: true, bandMode: 4, bodyType: "carbon", bands: ["yellow", "violet", "red", "gold"], ohms: 4700, value: "4.7 kΩ ±5%" },
      { xmin: 0.17, ymin: 0.2, xmax: 0.23, ymax: 0.72, vertical: true, bandMode: 5, bodyType: "metal", bands: ["white", "yellow", "violet", "red", "gold"], ohms: 94700, value: "94.7 kΩ ±5%" },
      { xmin: 0.29, ymin: 0.2, xmax: 0.35, ymax: 0.72, vertical: true, bandMode: 4, bodyType: "carbon", bands: ["yellow", "violet", "red", "gold"], ohms: 4700, value: "4.7 kΩ ±5%" },
      { xmin: 0.41, ymin: 0.2, xmax: 0.47, ymax: 0.72, vertical: true, bandMode: 4, bodyType: "carbon", bands: ["yellow", "violet", "red", "gold"], ohms: 4700, value: "4.7 kΩ ±5%" },
      { xmin: 0.53, ymin: 0.2, xmax: 0.59, ymax: 0.72, vertical: true, bandMode: 5, bodyType: "metal", bands: ["yellow", "violet", "red", "gold", "brown"], ohms: 47.2, value: "47.2 Ω ±1%" },
      { xmin: 0.65, ymin: 0.2, xmax: 0.71, ymax: 0.72, vertical: true, bandMode: 4, bodyType: "carbon", bands: ["yellow", "violet", "red", "gold"], ohms: 4700, value: "4.7 kΩ ±5%" },
    ];
    const mixedGrouped = LiveScanner.groupPreScannedResistors(mixedRow, "en");

    console.log(JSON.stringify({
      isolatedFlippedToMetal: isolatedBox1.bodyType === "metal" || isolatedBox4.bodyType === "metal",
      rawCount: rawPreScan.length,
      rawAllCarbon4: rawPreScan.every((r) => r.bodyType === "carbon" && r.bandMode === 4),
      groupedCount: groupedPreScan.length,
      groupedQty: groupedPreScan[0] ? groupedPreScan[0].quantity : 0,
      groupedBody: groupedPreScan[0] ? groupedPreScan[0].bodyType : "",
      groupedMode: groupedPreScan[0] ? groupedPreScan[0].bandMode : 0,
      groupedValue: groupedPreScan[0] ? groupedPreScan[0].value : "",
      groupedBoxesAllCarbon4: groupedPreScan[0]
        ? groupedPreScan[0].boxes.every((b) => b.bodyType === "carbon" && b.bandMode === 4)
        : false,
      mixedGroupCount: mixedGrouped.length,
      mixedGroupQty: mixedGrouped[0] ? mixedGrouped[0].quantity : 0,
      mixedGroupBody: mixedGrouped[0] ? mixedGrouped[0].bodyType : "",
      mixedGroupMode: mixedGrouped[0] ? mixedGrouped[0].bandMode : 0,
      mixedGroupValue: mixedGrouped[0] ? mixedGrouped[0].value : "",
      mixedBoxesAllCarbon4: mixedGrouped[0]
        ? mixedGrouped[0].boxes.every((b) => b.bodyType === "carbon" && b.bandMode === 4)
        : false,
    }));
    """

    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    assert res["isolatedFlippedToMetal"] is True
    assert res["rawCount"] == 6
    assert res["rawAllCarbon4"] is True
    assert res["groupedCount"] == 1
    assert res["groupedQty"] == 6
    assert res["groupedBody"] == "carbon"
    assert res["groupedMode"] == 4
    assert res["groupedValue"] == "4.7 kΩ ±5%"
    assert res["groupedBoxesAllCarbon4"] is True
    assert res["mixedGroupCount"] == 1
    assert res["mixedGroupQty"] == 6
    assert res["mixedGroupBody"] == "carbon"
    assert res["mixedGroupMode"] == 4
    assert res["mixedGroupValue"] == "4.7 kΩ ±5%"
    assert res["mixedBoxesAllCarbon4"] is True


def test_prescan_dark_and_green_cutting_mats_vs_esp32_pin_headers_and_e24_gate() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    node_script = r"""
    function makeBuffer(w, h, bgRgb) {
      const buf = new Uint8ClampedArray(w * h * 4);
      for (let i = 0; i < w * h; i++) {
        buf[i * 4] = bgRgb[0];
        buf[i * 4 + 1] = bgRgb[1];
        buf[i * 4 + 2] = bgRgb[2];
        buf[i * 4 + 3] = 255;
      }
      return buf;
    }

    function fillRect(buf, w, h, x1, y1, rw, rh, rgb) {
      const xEnd = Math.min(w, Math.round(x1 + rw));
      const yEnd = Math.min(h, Math.round(y1 + rh));
      for (let y = Math.max(0, Math.round(y1)); y < yEnd; y++) {
        for (let x = Math.max(0, Math.round(x1)); x < xEnd; x++) {
          const p = (y * w + x) * 4;
          buf[p] = rgb[0];
          buf[p + 1] = rgb[1];
          buf[p + 2] = rgb[2];
          buf[p + 3] = 255;
        }
      }
    }

    function sampleBilinear(srcBuf, sw, sh, fx, fy) {
      const x0 = Math.max(0, Math.min(sw - 1, Math.floor(fx)));
      const y0 = Math.max(0, Math.min(sh - 1, Math.floor(fy)));
      const x1 = Math.max(0, Math.min(sw - 1, x0 + 1));
      const y1 = Math.max(0, Math.min(sh - 1, y0 + 1));
      const wx = Math.max(0, Math.min(1, fx - x0));
      const wy = Math.max(0, Math.min(1, fy - y0));
      const out = [0, 0, 0, 255];
      for (let c = 0; c < 3; c++) {
        const v00 = srcBuf[(y0 * sw + x0) * 4 + c];
        const v10 = srcBuf[(y0 * sw + x1) * 4 + c];
        const v01 = srcBuf[(y1 * sw + x0) * 4 + c];
        const v11 = srcBuf[(y1 * sw + x1) * 4 + c];
        out[c] = Math.round((v00 * (1 - wx) + v10 * wx) * (1 - wy) + (v01 * (1 - wx) + v11 * wx) * wy);
      }
      return out;
    }

    function makeMockCanvas(initW, initH) {
      const canvas = {
        width: initW || 16,
        height: initH || 16,
        _buf: new Uint8ClampedArray((initW || 16) * (initH || 16) * 4),
        _tx: 0,
        _ty: 0,
        _rot: 0,
        getContext() {
          const self = this;
          return {
            save() {},
            restore() {
              self._tx = 0;
              self._ty = 0;
              self._rot = 0;
            },
            translate(tx, ty) {
              self._tx += tx;
              self._ty += ty;
            },
            rotate(rad) {
              self._rot += rad;
            },
            strokeRect() {},
            fillRect() {},
            drawImage(src, ...args) {
              if (self._buf.length !== self.width * self.height * 4) {
                self._buf = new Uint8ClampedArray(self.width * self.height * 4);
              }
              const sw = src.naturalWidth || src.width;
              const sh = src.naturalHeight || src.height;
              const sBuf = src._buf;
              let sx = 0, sy = 0, sWidth = sw, sHeight = sh;
              let dx = 0, dy = 0, dWidth = self.width, dHeight = self.height;
              if (args.length === 2) {
                [dx, dy] = args;
              } else if (args.length === 4) {
                [dx, dy, dWidth, dHeight] = args;
              } else if (args.length === 8) {
                [sx, sy, sWidth, sHeight, dx, dy, dWidth, dHeight] = args;
              }

              if (Math.abs(self._rot) < 1e-3) {
                for (let y = 0; y < self.height; y++) {
                  const v = (y - dy + 0.5) / Math.max(1, dHeight);
                  if (v < 0 || v > 1) continue;
                  const srcY = sy + v * sHeight;
                  for (let x = 0; x < self.width; x++) {
                    const u = (x - dx + 0.5) / Math.max(1, dWidth);
                    if (u < 0 || u > 1) continue;
                    const srcX = sx + u * sWidth;
                    const rgba = sampleBilinear(sBuf, sw, sh, srcX, srcY);
                    const o = (y * self.width + x) * 4;
                    self._buf[o] = rgba[0];
                    self._buf[o + 1] = rgba[1];
                    self._buf[o + 2] = rgba[2];
                    self._buf[o + 3] = 255;
                  }
                }
              } else {
                for (let cy = 0; cy < self.height; cy++) {
                  for (let cx = 0; cx < self.width; cx++) {
                    const lx = -(cy - self._ty);
                    const ly = cx - self._tx;
                    const u = (lx - dx + 0.5) / Math.max(1, dWidth);
                    const v = (ly - dy + 0.5) / Math.max(1, dHeight);
                    if (u < 0 || u > 1 || v < 0 || v > 1) continue;
                    const srcX = sx + u * sWidth;
                    const srcY = sy + v * sHeight;
                    const rgba = sampleBilinear(sBuf, sw, sh, srcX, srcY);
                    const o = (cy * self.width + cx) * 4;
                    self._buf[o] = rgba[0];
                    self._buf[o + 1] = rgba[1];
                    self._buf[o + 2] = rgba[2];
                    self._buf[o + 3] = 255;
                  }
                }
              }
            },
            getImageData(x, y, gw, gh) {
              if (self._buf.length !== self.width * self.height * 4) {
                self._buf = new Uint8ClampedArray(self.width * self.height * 4);
              }
              return { data: self._buf, width: gw, height: gh };
            },
          };
        },
      };
      return canvas;
    }

    global.window = {};
    global.document = {
      documentElement: { getAttribute: (k) => (k === "lang" ? "en" : null) },
      createElement: (tag) => (tag === "canvas" ? makeMockCanvas(16, 16) : {}),
    };
    delete require.cache[require.resolve("./app/static/js/resistor_scanner.js")];
    const Scanner = require("./app/static/js/resistor_scanner.js");

    // -------------------------------------------------------------------------
    // (A1) 6 Taped Resistors on a GREEN Cutting Mat (with grid lines + Green band!)
    //      5.1 kΩ ±5% (Green - Brown - Red - Gold) on green cutting mat [38, 118, 74]
    // -------------------------------------------------------------------------
    const gW = 320, gH = 240;
    const greenBuf = makeBuffer(gW, gH, [38, 118, 74]);
    // Subtle cutting-mat grid lines every 60 px
    for (let gx = 60; gx < gW; gx += 60) fillRect(greenBuf, gW, gH, gx, 0, 1, gH, [68, 146, 102]);
    for (let gy = 60; gy < gH; gy += 60) fillRect(greenBuf, gW, gH, 0, gy, gW, 1, [68, 146, 102]);
    for (let i = 0; i < 6; i++) {
      const rx = 32 + i * 44;
      const ry = 74;
      const rw = 19;
      const rh = 88;
      fillRect(greenBuf, gW, gH, rx + 8, 22, 3, 52, [175, 180, 186]);
      fillRect(greenBuf, gW, gH, rx + 8, 162, 3, 54, [175, 180, 186]);
      fillRect(greenBuf, gW, gH, rx, ry, rw, rh, [215, 184, 138]);
      fillRect(greenBuf, gW, gH, rx, ry + 14, rw, 7, [22, 163, 74]);   // Green (5)
      fillRect(greenBuf, gW, gH, rx, ry + 28, rw, 7, [124, 63, 28]);   // Brown (1)
      fillRect(greenBuf, gW, gH, rx, ry + 42, rw, 7, [215, 34, 34]);   // Red (x100)
      fillRect(greenBuf, gW, gH, rx, ry + 66, rw, 7, [201, 158, 42]);  // Gold (±5%)
    }
    const greenRes = Scanner.preScanImageElement(
      { naturalWidth: gW, naturalHeight: gH, width: gW, height: gH, _buf: greenBuf },
      "en"
    );

    // -------------------------------------------------------------------------
    // (A2) 6 Taped Blue 5-Band Resistors on a DARK / BLACK ESD Mat [26, 28, 32]
    //      10 kΩ ±1% (Brown - Black - Black - Red - Brown)
    // -------------------------------------------------------------------------
    const dW = 320, dH = 240;
    const darkBuf = makeBuffer(dW, dH, [26, 28, 32]);
    for (let i = 0; i < 6; i++) {
      const rx = 32 + i * 44;
      const ry = 74;
      const rw = 19;
      const rh = 88;
      fillRect(darkBuf, dW, dH, rx + 8, 22, 3, 52, [178, 184, 190]);
      fillRect(darkBuf, dW, dH, rx + 8, 162, 3, 54, [178, 184, 190]);
      fillRect(darkBuf, dW, dH, rx, ry, rw, rh, [68, 158, 218]);
      fillRect(darkBuf, dW, dH, rx, ry + 12, rw, 6, [124, 63, 28]);   // Brown (1)
      fillRect(darkBuf, dW, dH, rx, ry + 25, rw, 6, [20, 20, 22]);    // Black (0)
      fillRect(darkBuf, dW, dH, rx, ry + 38, rw, 6, [20, 20, 22]);    // Black (0)
      fillRect(darkBuf, dW, dH, rx, ry + 51, rw, 6, [215, 32, 32]);   // Red (x100)
      fillRect(darkBuf, dW, dH, rx, ry + 70, rw, 6, [124, 63, 28]);   // Brown (±1%)
    }
    const darkRes = Scanner.preScanImageElement(
      { naturalWidth: dW, naturalHeight: dH, width: dW, height: dH, _buf: darkBuf },
      "en"
    );

    // -------------------------------------------------------------------------
    // (B1) ESP32-C3 Dev-Board on a Green Cutting Mat:
    //      - Black PCB body with two 9-pin gold header strips along left & right edges
    //        (> 6 transitions + > 5.5:1 aspect + asymmetric PCB/mat flanks)
    //      - Silkscreen labels ("BOOT", "PWR", "IO8") as sharp white micro-strokes on PCB
    //      - Short 4-pin debug header & SMD components inside PCB
    // -------------------------------------------------------------------------
    const pcbW = 360, pcbH = 280;
    const espBuf = makeBuffer(pcbW, pcbH, [38, 118, 74]);
    // Black ESP32-C3 PCB rectangle in center
    fillRect(espBuf, pcbW, pcbH, 105, 34, 150, 212, [28, 31, 36]);
    // Metallic RF shield + USB-C port
    fillRect(espBuf, pcbW, pcbH, 138, 44, 84, 68, [176, 182, 188]);
    fillRect(espBuf, pcbW, pcbH, 156, 222, 48, 30, [186, 190, 196]);
    // Left & right 9-pin gold header strips along PCB edges + white silkscreen ("IO8", "BOOT", "PWR")
    for (let pin = 0; pin < 9; pin++) {
      const py = 54 + pin * 19;
      // Left header gold pad & dark housing
      fillRect(espBuf, pcbW, pcbH, 107, py, 14, 11, [206, 166, 52]);
      // Right header gold pad
      fillRect(espBuf, pcbW, pcbH, 239, py, 14, 11, [206, 166, 52]);
      // High-contrast white silkscreen strokes ("IO8", "GND", "PWR", "BOOT") next to headers
      for (let st = 0; st < 4; st++) {
        fillRect(espBuf, pcbW, pcbH, 125 + st * 4, py + (st % 2) * 3, 2, 7, [238, 242, 246]);
        fillRect(espBuf, pcbW, pcbH, 220 + st * 4, py + ((st + 1) % 2) * 3, 2, 7, [238, 242, 246]);
      }
    }
    // Also place a compact 8-pad strip with aspect <= 5.0 (22x96 -> 4.36:1) to test > 6 transitions gate directly
    const hdrStrip = makeBuffer(360, 90, [28, 30, 34]);
    for (let p = 0; p < 8; p++) {
      fillRect(hdrStrip, 360, 90, 36 + p * 38, 12, 20, 66, [206, 166, 52]);
    }
    const hdrScan = Scanner.analyzeHorizontalStripImageData(hdrStrip, 360, 90, 0.5);
    const espPreScan = Scanner.preScanImageElement(
      { naturalWidth: pcbW, naturalHeight: pcbH, width: pcbW, height: pcbH, _buf: espBuf },
      "en"
    );

    // -------------------------------------------------------------------------
    // (B2) Asymmetric PCB Edge + Silkscreen Check on an otherwise resistor-sized candidate:
    //      One longitudinal end has mat background [236, 240, 245], the other end has dark PCB
    //      with high-contrast silkscreen text strokes ("BOOT" / "IO8").
    // -------------------------------------------------------------------------
    const asymW = 240, asymH = 240;
    const asymBuf = makeBuffer(asymW, asymH, [236, 240, 245]);
    // Bottom half is dark PCB with silkscreen characters
    fillRect(asymBuf, asymW, asymH, 40, 148, 160, 84, [26, 30, 35]);
    for (let sx = 92; sx <= 144; sx += 5) {
      fillRect(asymBuf, asymW, asymH, sx, 152, 2, 10, [242, 244, 248]);
      fillRect(asymBuf, asymW, asymH, sx + 1, 166, 2, 8, [242, 244, 248]);
    }
    // Resistor-sized warm component straddling mat (top) and noisy PCB (bottom)
    fillRect(asymBuf, asymW, asymH, 108, 66, 20, 80, [214, 182, 138]);
    fillRect(asymBuf, asymW, asymH, 108, 78, 20, 7, [242, 204, 15]);
    fillRect(asymBuf, asymW, asymH, 108, 93, 20, 7, [128, 42, 168]);
    fillRect(asymBuf, asymW, asymH, 108, 108, 20, 7, [215, 34, 34]);
    fillRect(asymBuf, asymW, asymH, 108, 128, 20, 7, [201, 158, 42]);
    const asymPreScan = Scanner.preScanImageElement(
      { naturalWidth: asymW, naturalHeight: asymH, width: asymW, height: asymH, _buf: asymBuf },
      "en"
    );

    // -------------------------------------------------------------------------
    // (B3) User-Decides Policy: as soon as >= 1 genuine resistor component (past PCB/pin-header
    //      guards) is detected by offline resistor scan, keep detected components for the Inspector
    //      rather than silently discarding them into an automatic LLM call!
    // -------------------------------------------------------------------------
    const eW = 340, eH = 240;
    const nonE24Buf = makeBuffer(eW, eH, [236, 240, 245]);
    const testPatterns = [
      // 1) Brown (1) - Yellow (4) - Red (x100) - Gold = 1.4 kΩ (non-E24)
      [[124, 63, 28], [242, 204, 15], [215, 34, 34], [201, 158, 42]],
      // 2) Red (2) - Green (5) - Orange (x1k) - Gold = 25 kΩ (non-E24)
      [[215, 34, 34], [22, 163, 74], [234, 88, 12], [201, 158, 42]],
      // 3) Yellow (4) - Yellow (4) - Yellow (x10k) - Gold = 440 kΩ (non-E24)
      [[242, 204, 15], [242, 204, 15], [242, 204, 15], [201, 158, 42]],
      // 4) Yellow (4) - Violet (7) - Red (x100) - Gold = 4.7 kΩ (valid E24, only 1 of 4!)
      [[242, 204, 15], [128, 42, 168], [215, 34, 34], [201, 158, 42]],
    ];
    for (let i = 0; i < testPatterns.length; i++) {
      const rx = 34 + i * 76;
      const ry = 76;
      const rw = 20;
      const rh = 86;
      fillRect(nonE24Buf, eW, eH, rx + 8, 26, 3, 50, [172, 178, 185]);
      fillRect(nonE24Buf, eW, eH, rx + 8, 162, 3, 50, [172, 178, 185]);
      fillRect(nonE24Buf, eW, eH, rx, ry, rw, rh, [215, 184, 138]);
      const p = testPatterns[i];
      fillRect(nonE24Buf, eW, eH, rx, ry + 14, rw, 7, p[0]);
      fillRect(nonE24Buf, eW, eH, rx, ry + 28, rw, 7, p[1]);
      fillRect(nonE24Buf, eW, eH, rx, ry + 42, rw, 7, p[2]);
      fillRect(nonE24Buf, eW, eH, rx, ry + 66, rw, 7, p[3]);
    }
    const nonE24GateRes = Scanner.preScanImageElement(
      { naturalWidth: eW, naturalHeight: eH, width: eW, height: eH, _buf: nonE24Buf },
      "en"
    );

    console.log(JSON.stringify({
      greenCount: greenRes.length,
      greenQty: greenRes[0] ? greenRes[0].quantity : 0,
      greenValue: greenRes[0] ? greenRes[0].value : "",
      darkCount: darkRes.length,
      darkQty: darkRes[0] ? darkRes[0].quantity : 0,
      darkValue: darkRes[0] ? darkRes[0].value : "",
      hdrDetected: hdrScan.detected,
      hdrTooManyBands: Boolean(hdrScan.tooManyBands),
      espPreScanCount: espPreScan.length,
      asymPreScanCount: asymPreScan.length,
      nonE24GateCount: nonE24GateRes.length,
    }));
    """

    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout.strip())
    # (a) Resistors on green cutting mat and dark ESD mat continue to be detected accurately
    assert res["greenCount"] == 1
    assert res["greenQty"] == 6
    assert res["greenValue"] == "5.1 kΩ ±5%"
    assert res["darkCount"] == 1
    assert res["darkQty"] == 6
    assert res["darkValue"] == "10 kΩ ±1%"
    # (b) Pin headers (> 6 transitions / > 5.5:1) and PCB+silkscreen asymmetry are rejected,
    #     while >= 1 genuine detected resistor component opens in the Inspector so the user decides
    assert res["hdrDetected"] is False
    assert res["hdrTooManyBands"] is True
    assert res["espPreScanCount"] == 0
    assert res["asymPreScanCount"] == 0
    assert res["nonE24GateCount"] >= 1


async def test_inspector_analyze_full_image_with_ai_escape_hatch_starts_vision_job(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas.llm import DetectedBox, LLMCaptureResult
    from app.services.ai_job_service import AiJobService
    from app.services.llm_service import CaptureInferenceOutcome, LLMService

    await AiJobService.clear_all_jobs()

    prescan_payload = [
        {
            "xmin": 0.14,
            "ymin": 0.20,
            "xmax": 0.24,
            "ymax": 0.72,
            "vertical": True,
            "bandMode": 4,
            "bodyType": "carbon",
            "bands": ["yellow", "violet", "red", "gold"],
            "ohms": 4700,
            "tolerance": "±5%",
            "value": "4.7 kΩ ±5%",
            "name": "4.7 kOhm Resistor",
            "description": "Axial Carbon Film Resistor",
            "categoryPath": ["Electronics", "Resistors"],
            "package": "Axial",
            "footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
            "componentClass": "resistor",
        }
    ]

    # 1. Render pre-scan Inspector in English & verify both escape-hatch buttons exist
    await client.get("/lang/en")
    resp_en = await client.post(
        "/items/capture/jobs",
        data={
            "prompt_text": "",
            "prescan_resistors_json": json.dumps(prescan_payload),
            "prescan_only": "true",
        },
        files={"upload_image": ("esp32_c3_false_alarm.png", _make_png_bytes(), "image/png")},
        headers={"HX-Request": "true"},
    )
    assert resp_en.status_code == 200
    html_en = resp_en.text
    assert "client-resistor-prescan" in html_en
    assert 'id="stage-analyze-full-ai-btn"' in html_en
    assert 'id="telemetry-analyze-full-ai-btn"' not in html_en
    assert 'title="Analyze Full Image with AI"' in html_en
    assert "<span>AI</span>" in html_en

    # Extract job_id & staged_image_url from rendered Inspector
    job_marker = 'data-job-id="'
    j_start = html_en.index(job_marker) + len(job_marker)
    prescan_job_id = html_en[j_start : html_en.index('"', j_start)]
    img_marker = 'data-staged-image="'
    i_start = html_en.index(img_marker) + len(img_marker)
    staged_url = html_en[i_start : html_en.index('"', i_start)]
    assert prescan_job_id
    assert staged_url.startswith("/uploads/staged_")

    # Verify German i18n rendering of the Inspector escape-hatch buttons via GET /items/capture?job_id=...
    await client.get("/lang/de")
    resp_de = await client.get(f"/items/capture?job_id={prescan_job_id}")
    assert resp_de.status_code == 200
    ws_de = resp_de.text[resp_de.text.index('class="capture-review-workspace"') :]
    assert 'title="Gesamtes Bild mit KI analysieren"' in ws_de
    assert 'title="Notiz / MPN-Hinweis für KI hinzufügen"' in ws_de
    assert "<span>KI</span>" in ws_de
    assert 'id="telemetry-analyze-full-ai-btn"' not in ws_de
    await client.get("/lang/en")

    # 2. Click `✨ Analyze Full Image with AI` -> POST /items/capture/jobs/reanalyze-ai
    captured_calls: list[dict[str, object]] = []

    async def _fake_vision_analyze(
        cls_or_self: object,
        *,
        session: object,
        prompt_text: str = "",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        target_language: str = "en",
        job_id: str | None = None,
        record_usage: bool = True,
    ) -> CaptureInferenceOutcome:
        captured_calls.append(
            {
                "has_bytes": bool(image_bytes and len(image_bytes) > 100),
                "prompt_text": prompt_text,
            }
        )
        esp_item = LLMCaptureResult(
            suggested_name="ESP32-C3 SuperMini Development Board",
            category_path=["Electronics", "Microcontrollers"],
            is_new_category=False,
            description="RISC-V Wi-Fi / BLE development board with USB-C and pin headers",
            detected_quantity=1,
            suggested_unit="pcs",
            confidence=0.96,
            ocr_text="ESP32-C3 BOOT PWR IO8",
            bbox=[0.12, 0.25, 0.88, 0.75],
            attributes={
                "mpn": "ESP32-C3-SuperMini",
                "package": "Module",
                "component_class": "ic",
            },
        )
        return CaptureInferenceOutcome(
            result=esp_item,
            items=[esp_item],
            detections=[
                DetectedBox(
                    label="ESP32-C3 SuperMini Development Board",
                    xmin=0.25,
                    ymin=0.12,
                    xmax=0.75,
                    ymax=0.88,
                    ocr_text="ESP32-C3 BOOT PWR IO8",
                    group_index=1,
                )
            ],
            provider_used="mock-vision-llm",
            latency_ms=42,
            total_tokens=310,
        )

    monkeypatch.setattr(LLMService, "capture_multimodal", classmethod(_fake_vision_analyze))

    reanalyze_resp = await client.post(
        "/items/capture/jobs/reanalyze-ai",
        data={
            "job_id": prescan_job_id,
            "staged_image_url": staged_url,
        },
        headers={"HX-Request": "true", "Accept-Language": "en"},
    )
    assert reanalyze_resp.status_code == 200
    progress_html = reanalyze_resp.text
    assert 'id="ai-job-progress-bar"' in progress_html

    hx_trig = json.loads(reanalyze_resp.headers["HX-Trigger"])
    assert hx_trig["beakerAiJobState"]["running"] is True
    vision_job_id = hx_trig["beakerAiJobState"]["jobId"]
    assert vision_job_id != prescan_job_id

    # Wait briefly for background Vision-LLM task to finish and poll the result
    import asyncio

    for _ in range(30):
        job_obj = AiJobService.get_job(vision_job_id)
        if job_obj is not None and job_obj.status == "completed":
            break
        await asyncio.sleep(0.05)

    assert len(captured_calls) == 1
    assert captured_calls[0]["has_bytes"] is True

    poll_resp = await client.get(
        f"/items/capture/jobs/{vision_job_id}/poll",
        headers={"HX-Request": "true", "Accept-Language": "en"},
    )
    assert poll_resp.status_code == 200
    final_html = poll_resp.text
    assert "ESP32-C3 SuperMini Development Board" in final_html
    assert "mock-vision-llm" in final_html
    assert "client-resistor-prescan" not in final_html
    assert 'id="stage-analyze-full-ai-btn"' in final_html
    assert 'id="reanalyze-ai-confirm-dialog"' in final_html
    assert 'id="telemetry-analyze-full-ai-btn"' not in final_html


async def test_prescan_img_decode_webkit_fallback_drop_dedupe_and_no_llm_job(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil
    import subprocess
    from unittest.mock import AsyncMock

    # 1. Client-side JS verification: img.decode() (naturalWidth > 0), WebKit blank-canvas fallback,
    #    dropzone double-event deduplication, and htmx:configRequest prescan enforcement.
    node_bin = shutil.which("node")
    assert node_bin is not None
    node_script = r"""
    const fs = require("fs");
    const Scanner = require("./app/static/js/resistor_scanner.js");

    const hiddenInputs = {
      webcam_image_base64: { value: "", setAttribute(k, v) { this.attrVal = v; } },
      prescan_resistors_json: { value: "", setAttribute(k, v) { this.attrVal = v; } },
      prescan_only: { value: "", setAttribute(k, v) { this.attrVal = v; } },
      auto_llm_on_empty: { value: "", setAttribute(k, v) { this.attrVal = v; } },
    };
    const submittedPayloads = [];
    const fakeForm = {
      hasAttribute: (a) => a === "hx-post",
      querySelector: (sel) => {
        const m = sel.match(/name="([^"]+)"/);
        return m ? hiddenInputs[m[1]] : null;
      },
    };
    const documentListeners = {};
    global.localStorage = {
      _s: {},
      getItem(k) { return Object.prototype.hasOwnProperty.call(this._s, k) ? this._s[k] : null; },
      setItem(k, v) { this._s[k] = String(v); },
      removeItem(k) { delete this._s[k]; },
    };
    global.navigator = {};
    global.CustomEvent = function(name, opts) { this.type = name; this.detail = (opts && opts.detail) || null; };
    global.document = {
      documentElement: { getAttribute: () => "en", setAttribute: () => {} },
      visibilityState: "visible",
      getElementById: (id) => (id === "capture-analyze-form" ? fakeForm : null),
      querySelector: () => null,
      addEventListener: (ev, fn) => { documentListeners[ev] = fn; },
      removeEventListener: () => {},
    };
    global.URL = {
      createObjectURL: (f) => "blob:beaker/" + (f.name || "img"),
      revokeObjectURL: () => {},
    };
    const registered = {};
    global.Alpine = { data: (name, factory) => { registered[name] = factory; } };
    global.window = {
      document: global.document,
      localStorage: global.localStorage,
      URL: global.URL,
      BeakerResistorScanner: Scanner,
      htmx: {
        trigger: (_formEl, evName) => {
          if (evName === "submit") {
            submittedPayloads.push({
              prescan_resistors_json: hiddenInputs.prescan_resistors_json.value,
              prescan_only: hiddenInputs.prescan_only.value,
            });
          }
        },
      },
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => {},
    };
    global.BeakerResistorScanner = Scanner;

    eval(fs.readFileSync("./app/static/js/beaker.js", "utf8"));
    if (typeof documentListeners["alpine:init"] === "function") {
      documentListeners["alpine:init"]();
    }

    // Guard: undecoded <img> with naturalWidth === 0 must never fall back to layout .width
    const undecodedRes = Scanner.preScanImageElement({
      tagName: "IMG",
      naturalWidth: 0,
      naturalHeight: 0,
      width: 300,
      height: 150,
    });
    if (undecodedRes.length !== 0) {
      throw new Error("preScanImageElement must return [] when IMG naturalWidth === 0");
    }

    let decodeCalls = 0;
    const preScanCalls = [];
    let simulateBlankWebkitCanvas = false;

    global.Image = class MockImage {
      constructor() {
        this.tagName = "IMG";
        this.complete = false;
        this.naturalWidth = 0;
        this.naturalHeight = 0;
      }
      set src(v) {
        this._src = v;
        // Fire onload BEFORE decode() populates naturalWidth > 0
        Promise.resolve().then(() => {
          if (typeof this.onload === "function") this.onload();
        });
      }
      get src() { return this._src; }
      async decode() {
        await new Promise((r) => setTimeout(r, 15));
        decodeCalls += 1;
        this.complete = true;
        this.naturalWidth = 1024;
        this.naturalHeight = 1024;
      }
    };
    global.window.Image = global.Image;

    global.createImageBitmap = async (file) => ({
      width: 2560,
      height: 2052,
      fromBitmap: true,
      fileName: file.name,
      close() { this.closed = true; },
    });

    Scanner.hasDecodedCanvasPixels = (el) => {
      if (simulateBlankWebkitCanvas && el && el.tagName === "IMG") return false;
      return true;
    };

    Scanner.preScanImageElement = (el) => {
      preScanCalls.push({
        tagName: el.tagName || "BITMAP",
        naturalWidth: el.naturalWidth || 0,
        width: el.width || 0,
        fromBitmap: Boolean(el.fromBitmap),
      });
      if (el.tagName === "IMG" && !(el.naturalWidth > 0 && el.naturalHeight > 0)) {
        throw new Error("preScanImageElement invoked before img.decode() set naturalWidth > 0!");
      }
      return [{
        xmin: 0.05, ymin: 0.34, xmax: 0.12, ymax: 0.58,
        quantity: 2,
        bandMode: 4,
        bodyType: "carbon",
        bands: ["red", "red", "red", "gold"],
        ohms: 2200,
        value: "2.2 kΩ ±5%",
        name: "2.2 kOhm Resistor",
        boxes: [
          { xmin: 0.05, ymin: 0.34, xmax: 0.12, ymax: 0.58 },
          { xmin: 0.14, ymin: 0.34, xmax: 0.21, ymax: 0.58 },
        ],
      }];
    };

    (async () => {
      const cap = registered["multimodalCapture"]();
      const hostListeners = {};
      cap.$el = {
        dataset: { userId: "1", autoSubmitPhoto: "true", autoLlmEmpty: "true", initialMode: "photo" },
        querySelector: (id) => (id === "#capture-analyze-form" ? fakeForm : null),
        addEventListener: (ev, fn) => { hostListeners[ev] = fn; },
      };
      cap.$nextTick = (cb) => cb();

      const uploadInputEl = { value: "", files: [] };
      cap.$refs = { uploadInput: uploadInputEl, cameraInput: { value: "" } };
      cap.init();

      // Test A: Upload waits for complete img.decode() (naturalWidth > 0) before preScanImageElement
      const fileA = { name: "resistors_2k2.jpg", size: 66709 };
      await cap.handlePhotoAcquired("blob:beaker/resistors_2k2.jpg", { file: fileA });

      // Test B: WebKit blank detached-IMG fallback to createImageBitmap(file)
      simulateBlankWebkitCanvas = true;
      const fileB = { name: "resistors_470k.webp", size: 120000 };
      await cap.handlePhotoAcquired("blob:beaker/resistors_470k.webp", { file: fileB });

      // Test C: Dropzone double-event deduplication (setting uploadInput.files firing duplicate @change)
      simulateBlankWebkitCanvas = false;
      const fileC = { name: "dropped_resistors.jpg", size: 88000 };
      global.DataTransfer = class {
        constructor() { this.files = []; this.items = { add: (f) => this.files.push(f) }; }
      };
      let nativeChangeTriggered = false;
      Object.defineProperty(uploadInputEl, "files", {
        set(v) {
          this._files = v;
          nativeChangeTriggered = true;
          cap.onUploadFile({ target: uploadInputEl });
        },
        get() { return this._files; },
      });
      cap.onDropFile({ dataTransfer: { files: [fileC] } });
      await new Promise((r) => setTimeout(r, 60));

      // Test D: htmx:configRequest enforces prescan parameters
      const cfgDetail = { parameters: {} };
      hostListeners["htmx:configRequest"]({ detail: cfgDetail });
      if (!cfgDetail.parameters.prescan_resistors_json || cfgDetail.parameters.prescan_only !== "true") {
        throw new Error("htmx:configRequest must enforce prescan_resistors_json and prescan_only=true");
      }

      if (decodeCalls < 2) throw new Error("Expected img.decode() calls, got " + decodeCalls);
      if (!nativeChangeTriggered) throw new Error("Expected mock native change to fire");
      if (preScanCalls.length !== 3) throw new Error("Expected exactly 3 preScanImageElement calls, got " + preScanCalls.length);
      if (preScanCalls[0].naturalWidth !== 1024) throw new Error("Call 1 must have decoded naturalWidth=1024");
      if (!preScanCalls[1].fromBitmap || preScanCalls[1].width !== 2560) {
        throw new Error("Call 2 must fall back to decoded ImageBitmap when WebKit IMG canvas is blank");
      }
      if (submittedPayloads.length !== 3) {
        throw new Error("Expected 3 single form submissions (no duplicate drop race), got " + submittedPayloads.length);
      }
      for (const p of submittedPayloads) {
        if (!p.prescan_resistors_json || p.prescan_only !== "true") {
          throw new Error("Submitted payload missed prescan_resistors_json or prescan_only=true");
        }
      }
      console.log("OK");
    })().catch((err) => {
      console.error(err);
      process.exit(1);
    });
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node prescan decode test failed: {proc.stderr or proc.stdout}"
    assert proc.stdout.strip() == "OK"

    # 2. Backend guarantee: >= 1 detected resistor box opens client-resistor-prescan Inspector immediately
    #    and NEVER calls LLMService.capture_multimodal or starts a Vision-LLM job (even if a stale job ran).
    llm_mock = AsyncMock(side_effect=AssertionError("Vision LLM must NOT be called when >= 1 prescan resistor box exists"))
    monkeypatch.setattr("app.services.llm_service.LLMService.capture_multimodal", llm_mock)

    prescan_hit = [
        {
            "xmin": 0.05,
            "ymin": 0.34,
            "xmax": 0.12,
            "ymax": 0.58,
            "vertical": True,
            "quantity": 2,
            "bandMode": 4,
            "bodyType": "carbon",
            "bands": ["red", "red", "red", "gold"],
            "ohms": 2200,
            "value": "2.2 kΩ ±5%",
            "name": "2.2 kOhm Resistor",
            "boxes": [
                {"xmin": 0.05, "ymin": 0.34, "xmax": 0.12, "ymax": 0.58},
                {"xmin": 0.14, "ymin": 0.34, "xmax": 0.21, "ymax": 0.58},
            ],
        }
    ]
    png_bytes = _make_png_bytes(640, 480)

    # POST /items/capture/jobs -> instant client-resistor-prescan Inspector, running=False
    jobs_resp = await client.post(
        "/items/capture/jobs",
        data={
            "prompt_text": "",
            "storage_location_id": "",
            "prescan_resistors_json": json.dumps(prescan_hit),
            "prescan_only": "true",
            "auto_llm_on_empty": "true",
        },
        files={"upload_image": ("resistors_2k2.png", png_bytes, "image/png")},
        headers={"HX-Request": "true"},
    )
    assert jobs_resp.status_code == 200
    assert "client-resistor-prescan" in jobs_resp.text
    assert "2.2 kOhm Resistor" in jobs_resp.text
    hx_state = json.loads(jobs_resp.headers["HX-Trigger"])
    assert hx_state["beakerAiJobState"]["running"] is False
    llm_mock.assert_not_called()

    # POST /items/capture/analyze -> also honors prescan_resistors_json without calling Vision LLM
    analyze_resp = await client.post(
        "/items/capture/analyze",
        data={
            "prompt_text": "",
            "storage_location_id": "",
            "prescan_resistors_json": json.dumps(prescan_hit),
            "prescan_only": "true",
            "auto_llm_on_empty": "true",
        },
        files={"upload_image": ("resistors_2k2.png", png_bytes, "image/png")},
        headers={"HX-Request": "true"},
    )
    assert analyze_resp.status_code == 200
    assert "client-resistor-prescan" in analyze_resp.text
    llm_mock.assert_not_called()





