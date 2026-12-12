from __future__ import annotations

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

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int = 800, height: int = 600) -> bytes:
    img = Image.new("RGB", (width, height), (32, 40, 52))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_cat_combobox_test.db"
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


async def test_inspector_category_combobox_shows_all_categories_without_clearing_value(
    client: AsyncClient,
) -> None:
    async def _fake_ic(*_a, **_kw):
        return {
            "components": [
                {
                    "ocr_text": "CD4011BE",
                    "component_class": "ic",
                    "suggested_name": "CD4011BE Quad NAND Gate",
                    "category_path": ["Electronics", "Integrated Circuits (ICs)"],
                    "mpn": "CD4011BE",
                    "package": "DIP-14",
                    "ymin": 0.15,
                    "xmin": 0.15,
                    "ymax": 0.65,
                    "xmax": 0.65,
                    "confidence": 0.94,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_ic,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("ic.png", _make_png_bytes(), "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html = resp.text

    # Must not attach native HTML5 datalist filtering (`list="existing-categories-datalist"`)
    # which hides all other categories until the pre-filled value is manually deleted.
    assert 'list="existing-categories-datalist"' not in html
    assert "data-existing-categories=" in html
    assert 'class="cat-combobox-wrap"' in html
    assert 'class="cat-combobox-toggle"' in html
    assert 'class="cat-combobox-dropdown"' in html

    css_text = (await client.get("/static/css/beaker.css")).text
    assert ".cat-combobox-dropdown" in css_text
    assert ".kiosk-mode .cat-combobox-toggle" in css_text
    assert ".kiosk-mode .cat-combobox-option" in css_text

    node_bin = shutil.which("node")
    assert node_bin is not None
    node_script = """
    const fs = require("fs");
    const registered = {};
    const documentListeners = {};
    global.window = {
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => {},
      setTimeout: () => 1,
      clearTimeout: () => {},
      requestAnimationFrame: (cb) => { cb(); return 1; },
      CustomEvent: function(name, opts) { this.type = name; this.detail = opts && opts.detail; },
      beakerInspectorStorageKey: () => "k",
      beakerLoadCaptureInspectorState: () => null,
      beakerClearCaptureInspectorState: () => {},
      beakerSaveCaptureInspectorState: () => {},
    };
    global.document = {
      documentElement: { getAttribute: () => "dark", setAttribute: () => {} },
      visibilityState: "visible",
      querySelector: () => null,
      getElementById: () => null,
      addEventListener: (ev, cb) => { documentListeners[ev] = cb; },
      removeEventListener: () => {},
    };
    global.Alpine = {
      data: (name, fn) => { registered[name] = fn; },
    };
    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    eval(code);
    if (typeof documentListeners["alpine:init"] === "function") {
      documentListeners["alpine:init"]();
    }

    const allCats = [
      "Elektronik > Aktive Bauteile > Transistoren",
      "Elektronik > Integrierte Schaltkreise (ICs)",
      "Elektronik > Passive Bauteile > Kondensatoren",
      "Elektronik > Passive Bauteile > Widerstände",
      "Mechanik > Befestigung",
    ];

    const inst = registered.footprintPicker("", "", 1);
    inst.$nextTick = (cb) => cb();
    inst.$refs = {};
    inst.$el = {
      dataset: {
        jobId: "job-1",
        userId: "1",
        existingCategories: JSON.stringify(allCats),
        inspectorItems: JSON.stringify([
          {
            uid: "item-0",
            included: true,
            name: "CD4011BE",
            quantity: 1,
            categoryPath: "Elektronik > Integrierte Schaltkreise (ICs)",
            isNewCategory: false,
            approveNewCategory: true,
            boxes: [],
          },
        ]),
      },
      querySelector: () => null,
      querySelectorAll: () => [],
    };
    inst.init();

    // 1. Pre-filled recognized category: opening dropdown via focus/click shows ALL categories
    inst.openCategoryDropdown(0, false);
    const initialOptions = inst.categoryOptionsFor(0).slice();
    const initialOpen = inst.isCategoryDropdownOpen(0);
    const initialActiveIdx = inst.categoryActiveOptionIdx;

    // 2. Selecting a different category without deleting old text
    inst.selectCategoryOption(0, "Elektronik > Passive Bauteile > Kondensatoren");
    const afterSelectVal = inst.items[0].categoryPath;
    const afterSelectClosed = !inst.isCategoryDropdownOpen(0);
    const afterSelectIsNew = inst.items[0].isNewCategory;

    // 3. Re-opening via chevron toggle still lists ALL categories
    inst.toggleCategoryDropdown(0);
    const reopenOptions = inst.categoryOptionsFor(0).slice();

    // 4. Typing in the field filters options & marks custom category as new
    inst.items[0].categoryPath = "Wider";
    inst.onCategoryInput(0);
    const filteredOptions = inst.categoryOptionsFor(0).slice();
    const typedIsNew = inst.items[0].isNewCategory;

    // 5. Clicking chevron toggle while filtered reveals ALL categories instead of requiring deletion
    inst.toggleCategoryDropdown(0);
    const unfilteredViaToggle = inst.categoryOptionsFor(0).slice();
    const stillOpenAfterUnfilter = inst.isCategoryDropdownOpen(0);

    // 6. Clicking chevron toggle again when already showing all categories closes dropdown
    inst.toggleCategoryDropdown(0);
    const closedOnSecondToggle = !inst.isCategoryDropdownOpen(0);

    // 7. Keyboard navigation (ArrowDown opens all, ArrowDown moves, Enter selects)
    let prevented = false;
    const mkEv = (key) => ({
      key,
      preventDefault: () => { prevented = true; },
      stopPropagation: () => {},
    });
    inst.items[0].categoryPath = "Elektronik > Aktive Bauteile > Transistoren";
    inst.onCategoryKeydown(mkEv("ArrowDown"), 0); // opens at index 0
    inst.onCategoryKeydown(mkEv("ArrowDown"), 0); // moves to index 1
    inst.onCategoryKeydown(mkEv("Enter"), 0);     // selects index 1
    const keyboardSelectedVal = inst.items[0].categoryPath;

    console.log(JSON.stringify({
      initialOpen,
      initialOptions,
      initialActiveIdx,
      afterSelectVal,
      afterSelectClosed,
      afterSelectIsNew,
      reopenOptions,
      filteredOptions,
      typedIsNew,
      unfilteredViaToggle,
      stillOpenAfterUnfilter,
      closedOnSecondToggle,
      prevented,
      keyboardSelectedVal,
    }));
    """
    proc = subprocess.run(
        [node_bin, "-e", node_script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed: {proc.stderr or proc.stdout}"
    res = json.loads(proc.stdout.strip())
    assert res["initialOpen"] is True
    assert len(res["initialOptions"]) == 5
    assert res["initialActiveIdx"] == 1
    assert res["afterSelectVal"] == "Elektronik > Passive Bauteile > Kondensatoren"
    assert res["afterSelectClosed"] is True
    assert res["afterSelectIsNew"] is False
    assert len(res["reopenOptions"]) == 5
    assert res["filteredOptions"] == ["Elektronik > Passive Bauteile > Widerstände"]
    assert res["typedIsNew"] is True
    assert len(res["unfilteredViaToggle"]) == 5
    assert res["stillOpenAfterUnfilter"] is True
    assert res["closedOnSecondToggle"] is True
    assert res["prevented"] is True
    assert res["keyboardSelectedVal"] == "Elektronik > Integrierte Schaltkreise (ICs)"
