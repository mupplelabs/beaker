from __future__ import annotations

import html as html_lib
import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.schemas.llm import (
    LLMCaptureResult,
    LLMComponentStructuredItem,
    LLMCropCaptureSchema,
)
from app.services import AiJobService, AuthService, InventoryService
from app.services.llm_service import (
    DEFAULT_CROP_VISION_PROMPT,
    DEFAULT_VISION_PROMPT,
    LLMService,
    TokenUsageMetrics,
    _build_gemini_crop_schema,
    _build_gemini_multi_schema,
    _build_openai_crop_schema,
    _build_openai_multi_schema,
    _provider_token_usage,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_png_bytes(width: int = 1200, height: int = 900) -> bytes:
    img = Image.new("RGB", (width, height), (28, 38, 52))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_ocr_inspector_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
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


def test_llm_structured_output_schemas_place_ocr_text_first() -> None:
    # 1. Pydantic schemas: ocr_text must precede suggested_name, description, category_path, attributes
    capture_keys = list(LLMCaptureResult.model_fields.keys())
    assert capture_keys[0] == "ocr_text"
    for later_field in ("suggested_name", "description", "category_path", "attributes"):
        assert capture_keys.index("ocr_text") < capture_keys.index(later_field)

    multi_item_keys = list(LLMComponentStructuredItem.model_fields.keys())
    assert multi_item_keys[0] == "ocr_text"
    for later_field in ("suggested_name", "description", "category_path", "attributes"):
        assert multi_item_keys.index("ocr_text") < multi_item_keys.index(later_field)

    crop_keys = list(LLMCropCaptureSchema.model_fields.keys())
    assert crop_keys[:5] == [
        "ocr_text",
        "suggested_name",
        "description",
        "category_path",
        "attributes",
    ]

    # 2. Provider JSON/OpenAPI structured schemas (full capture & single crop)
    for multi_schema in (_build_gemini_multi_schema(), _build_openai_multi_schema()):
        item_obj = multi_schema["properties"]["components"]["items"]
        prop_keys = list(item_obj["properties"].keys())
        assert prop_keys[0] == "ocr_text"
        assert prop_keys.index("ocr_text") < prop_keys.index("suggested_name")
        assert prop_keys.index("ocr_text") < prop_keys.index("description")
        assert prop_keys.index("ocr_text") < prop_keys.index("category_path")
        assert prop_keys.index("ocr_text") < prop_keys.index("mpn")
        assert item_obj["required"][0] == "ocr_text"

    for crop_schema in (_build_gemini_crop_schema(), _build_openai_crop_schema()):
        prop_keys = list(crop_schema["properties"].keys())
        assert prop_keys[:5] == [
            "ocr_text",
            "suggested_name",
            "description",
            "category_path",
            "attributes",
        ]
        assert crop_schema["required"][0] == "ocr_text"


def test_prompts_enforce_ocr_first_ti_shortcodes_and_no_generic_ne555() -> None:
    prompt_txt = (REPO_ROOT / "plugins" / "electronics" / "prompt.txt").read_text(encoding="utf-8")

    for text in (prompt_txt, DEFAULT_VISION_PROMPT, DEFAULT_CROP_VISION_PROMPT):
        assert "ocr_text" in text
        assert "L072CP" in text and "TL072CP" in text
        assert "L082CP" in text and "TL082CP" in text
        assert "L062CP" in text and "TL062CP" in text
        assert "NE555" in text and "555" in text

    sys_multi = LLMService._build_system_prompt("en", [["Electronics", "Integrated Circuits"]], is_crop=False)
    sys_crop = LLMService._build_system_prompt("de", [["Elektronik", "Integrierte Schaltkreise"]], is_crop=True)
    # Example JSON in both system prompts starts with "ocr_text" before "suggested_name"
    assert sys_multi.rindex('"ocr_text"') < sys_multi.rindex('"suggested_name"')
    assert sys_crop.rindex('"ocr_text"') < sys_crop.rindex('"suggested_name"')


async def test_multiline_ocr_ti_shortcode_expansion_and_crop_schema_dispatch(
    client: AsyncClient,
) -> None:
    # 1. Full capture where VLM reads multi-line TI short-code "2A572M\nL072CP"
    #    and wrongly guesses DIP-8 default "NE555P" -> reconciled to TL072CP!
    async def _fake_multiline_dip8(*_args, **_kwargs):
        _provider_token_usage.set(TokenUsageMetrics(220, 80, 300))
        return {
            "components": [
                {
                    "ocr_text": "2A572M\nL072CP",
                    "component_class": "ic",
                    "suggested_name": "NE555P Timer",
                    "description": "8-pin DIP integrated circuit",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "mpn": "NE555P",
                    "package": "DIP-8",
                    "ymin": 0.18,
                    "xmin": 0.22,
                    "ymax": 0.56,
                    "xmax": 0.64,
                    "confidence": 0.92,
                },
                {
                    "ocr_text": "3B119K\nL082CP",
                    "component_class": "ic",
                    "suggested_name": "L082CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "mpn": "L082CP",
                    "package": "DIP-8",
                    "ymin": 0.60,
                    "xmin": 0.20,
                    "ymax": 0.88,
                    "xmax": 0.55,
                    "confidence": 0.90,
                },
                {
                    "ocr_text": "1C904A\nL062CP",
                    "component_class": "ic",
                    "suggested_name": "L062CP Op-Amp",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "mpn": "L062CP",
                    "package": "SOIC-8",
                    "ymin": 0.60,
                    "xmin": 0.60,
                    "ymax": 0.88,
                    "xmax": 0.90,
                    "confidence": 0.91,
                },
            ]
        }

    png_bytes = _make_png_bytes()
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_multiline_dip8,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("ti_opamps.png", png_bytes, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    review_html = resp.text

    items_marker = 'data-inspector-items="'
    i_start = review_html.index(items_marker) + len(items_marker)
    i_end = review_html.index('"', i_start)
    inspector_items = json.loads(html_lib.unescape(review_html[i_start:i_end]))

    assert len(inspector_items) == 3
    # Item 0: NE555P stripped because '555' not in ocr_text; L072CP expanded to TL072CP
    assert inspector_items[0]["ocrText"] == "2A572M\nL072CP"
    assert inspector_items[0]["detected_ocr"] == "2A572M\nL072CP"
    assert inspector_items[0]["mpn"] == "TL072CP"
    assert inspector_items[0]["name"] == "TL072CP"
    assert inspector_items[0]["manufacturer"] == "Texas Instruments"
    assert "555" not in inspector_items[0]["name"]

    # Item 1 & 2: L082CP -> TL082CP and L062CP -> TL062CP
    assert inspector_items[1]["mpn"] == "TL082CP"
    assert inspector_items[1]["name"] == "TL082CP"
    assert inspector_items[2]["mpn"] == "TL062CP"
    assert inspector_items[2]["name"] == "TL062CP Op-Amp"

    # 2. Verify interactive OCR token quick-select pills & target toggle in Inspector markup
    assert 'class="inspector-ocr-panel"' in review_html
    assert 'class="ocr-token-pills"' in review_html
    assert 'class="ocr-token-pill mono"' in review_html
    assert "ocrTokensFor(0)" in review_html
    assert "applyOcrToken(0, tok.value)" in review_html
    assert "toggleOcrApplyTarget()" in review_html
    assert 'x-model="items[0].name"' in review_html
    assert 'x-model="items[0].mpn"' in review_html

    # 3. Verify POST /items/capture/analyze-crop sends BeakerCropComponentCapture schema (ocr_text first)
    staged_marker = 'name="staged_image_url" value="'
    s_start = review_html.index(staged_marker) + len(staged_marker)
    staged_url = review_html[s_start : review_html.index('"', s_start)]

    captured_http_json: dict[str, object] = {}
    orig_async_post = httpx.AsyncClient.post

    async def _fake_httpx_post(self_client, url: str, *args, **kw):
        if "/chat/completions" not in str(url):
            return await orig_async_post(self_client, url, *args, **kw)
        captured_http_json["url"] = url
        captured_http_json["payload"] = kw.get("json")
        llm_reply = {
            "ocr_text": "2A572M\nL072CP",
            "suggested_name": "L072CP Dual JFET Op-Amp",
            "description": "Low-noise JFET input op-amp",
            "category_path": ["Electronics", "Integrated Circuits"],
            "attributes": {
                "component_class": "ic",
                "mpn": "L072CP",
                "manufacturer": "TI",
                "package": "DIP-8",
            },
            "confidence": 0.97,
        }
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(llm_reply)}}],
                "usage": {"prompt_tokens": 190, "completion_tokens": 60, "total_tokens": 250},
            },
        )

    with patch.object(httpx.AsyncClient, "post", new=_fake_httpx_post):
        crop_resp = await client.post(
            "/items/capture/analyze-crop",
            json={
                "staged_image_url": staged_url,
                "x": 0.22,
                "y": 0.18,
                "w": 0.42,
                "h": 0.38,
                "padding": 0.12,
                "rotation_deg": 0,
            },
        )

    assert crop_resp.status_code == 200
    crop_body = crop_resp.json()
    assert list(crop_body.keys())[:3] == ["ok", "ocr_text", "suggested_name"]
    assert crop_body["ocr_text"] == "2A572M\nL072CP"
    assert crop_body["attributes"]["mpn"] == "TL072CP"
    assert crop_body["suggested_name"] == "TL072CP Dual JFET Op-Amp"

    sent_payload = captured_http_json["payload"]
    assert isinstance(sent_payload, dict)
    rf = sent_payload["response_format"]["json_schema"]
    assert rf["name"] == "BeakerCropComponentCapture"
    assert list(rf["schema"]["properties"].keys())[0] == "ocr_text"
    assert rf["schema"]["required"][0] == "ocr_text"


async def test_ocr_token_js_logic_and_desktop_mobile_375x812_ergonomics(
    client: AsyncClient,
) -> None:
    js_text = (await client.get("/static/js/beaker.js")).text
    css_text = (await client.get("/static/css/beaker.css")).text

    # Verify Alpine.js token splitting, case-insensitive deduplication, full-string pill & apply modes
    assert "parseOcrTokens(rawText)" in js_text
    assert ".split(/\\s+/)" in js_text
    assert "applyOcrToken(idx, tokenValue)" in js_text
    assert "toggleOcrApplyTarget()" in js_text
    assert 'this.ocrApplyTarget !== "mpn"' in js_text
    assert "openBoxInLoupe(itemIdx, localIdx = 0)" in js_text
    assert 'this.setStageViewMode("loupe")' in js_text

    # Verify >= 44x44px touch targets & >= 8px gap in Inspector header actions (Desktop & Mobile < 768px)
    nav_actions_match = re.search(r"\.inspector-nav-actions\s*\{([^}]*)\}", css_text, re.S)
    assert nav_actions_match is not None
    assert "gap: 8px" in nav_actions_match.group(1)

    step_btn_match = re.search(r"\.inspector-step-btn\s*\{([^}]*)\}", css_text, re.S)
    assert step_btn_match is not None
    assert "min-block-size: 44px" in step_btn_match.group(1)
    assert "min-inline-size: 44px" in step_btn_match.group(1)

    # Verify touch-target height (36-44 px standard/mobile, >= 48 px in kiosk mode) and 375x812 mobile wrapping
    pill_match = re.search(r"\.ocr-token-pill\s*\{([^}]*)\}", css_text, re.S)
    assert pill_match is not None
    pill_css = pill_match.group(1)
    height_match = re.search(r"min-block-size:\s*(\d+)px", pill_css)
    assert height_match is not None
    pill_height = int(height_match.group(1))
    assert 36 <= pill_height <= 44

    pills_wrap = re.search(r"\.ocr-token-pills\s*\{([^}]*)\}", css_text, re.S)
    assert pills_wrap is not None
    assert "flex-wrap: wrap" in pills_wrap.group(1)

    # Kiosk mode enforces >= 48px (--touch-min) and mobile <= 680px / <= 480px stacks core grid cleanly at 375x812
    assert ".kiosk-mode .ocr-token-pill" in css_text
    assert "@media (max-width: 680px)" in css_text
    assert "@media (max-width: 480px)" in css_text

    # Verify German locale rendering as well
    client.cookies.set("beaker_locale", "de")
    async def _fake_de(*_a, **_kw):
        return {
            "components": [
                {
                    "ocr_text": "2A572M\nL072CP\nL072CP",
                    "component_class": "ic",
                    "suggested_name": "TL072CP",
                    "category_path": ["Elektronik", "Integrierte Schaltkreise"],
                    "mpn": "TL072CP",
                    "package": "DIP-8",
                    "ymin": 0.1,
                    "xmin": 0.1,
                    "ymax": 0.5,
                    "xmax": 0.5,
                    "confidence": 0.95,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_de,
    ):
        de_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("de_ic.png", _make_png_bytes(375, 812), "image/png")},
            headers={"HX-Request": "true"},
        )
    assert de_resp.status_code == 200
    assert "Erkannter Aufdruck (OCR)" in de_resp.text
    assert "→ Nur MPN" in de_resp.text
    assert "→ Name + MPN" in de_resp.text
    assert "▾ Alle anzeigen" in de_resp.text
    assert "▴ Weniger" in de_resp.text


async def test_compact_ocr_collapse_token_prioritization_and_board_pinout_prompt(
    client: AsyncClient,
) -> None:
    # 1. Prompt rules: IC full transcription vs. board model/vendor/chip/version only (no pinout noise)
    prompt_txt = (REPO_ROOT / "plugins" / "electronics" / "prompt.txt").read_text(encoding="utf-8")
    for text in (prompt_txt, DEFAULT_VISION_PROMPT, DEFAULT_CROP_VISION_PROMPT):
        assert "ESP8266MOD" in text
        assert "AI-THINKER" in text
        assert "LoLin" in text
        for pin_label in ("D0", "D8", "3V", "GND", "VIN", "RX", "TX", "RST", "EN"):
            assert pin_label in text

    # 2. Dev-board capture with noisy OCR in German locale (375x812 mobile & desktop markup)
    client.cookies.set("beaker_locale", "de")
    noisy_esp_ocr = (
        "MODEL: ESP8266MOD\n"
        "VENDOR: AI-THINKER\n"
        "VERSION: V3\n"
        "ID: 2AL3B-ESP12\n"
        "ISM: 2.4GHz\n"
        "PA: +25dBm\n"
        "802.11b/g/n\n"
        "LoLin NodeMcu CH340G ESP-12E MOD-WIFI-ESP8266\n"
        "G D0 D1 D2 D3 D4 D5 D6 D7 D8 3V RX TX EN RST GND VIN A0 VU S0 S1 S2 S3 SC SK"
    )

    async def _fake_noisy_board(*_a, **_kw):
        return {
            "components": [
                {
                    "ocr_text": noisy_esp_ocr,
                    "component_class": "board",
                    "suggested_name": "NodeMCU V3 ESP8266MOD",
                    "category_path": ["Elektronik", "Entwicklungsboards"],
                    "mpn": "ESP8266MOD",
                    "manufacturer": "AI-Thinker / LoLin",
                    "package": "Module",
                    "ymin": 0.08,
                    "xmin": 0.12,
                    "ymax": 0.92,
                    "xmax": 0.88,
                    "confidence": 0.94,
                }
            ]
        }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_noisy_board,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("nodemcu_esp8266.png", _make_png_bytes(375, 812), "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html_out = resp.text

    # Core fields (Name, MPN, Quantity) must stay strictly ABOVE Detected Marking (OCR),
    # and Category / Storage Bin / Footprint stay directly below the compact OCR block.
    pane_start = html_out.index('id="inspector-item-pane-0"')
    pane_end = html_out.index("<!-- Dynamic Inspector Panes", pane_start)
    pane0 = html_out[pane_start:pane_end]

    pos_name = pane0.index('id="inspector-name-0"')
    pos_mpn = pane0.index('id="inspector-mpn-0"')
    pos_qty = pane0.index('id="inspector-qty-0"')
    pos_ocr = pane0.index('class="inspector-ocr-panel"')
    pos_cat = pane0.index('id="inspector-cat-0"')
    pos_loc = pane0.index('id="inspector-loc-0"')
    pos_fp = pane0.index('id="batch-fp-0"')
    assert pos_name < pos_mpn < pos_qty < pos_ocr < pos_cat < pos_loc < pos_fp

    # Line-clamp-2 default + collapse/expand toggle + max 6 visible pills with +X mehr toggle
    assert "line-clamp-2" in pane0
    assert "isOcrCollapsible(0)" in pane0
    assert "toggleOcrExpanded(0)" in pane0
    assert "visibleOcrTokensFor(0)" in pane0
    assert "toggleOcrPillsExpanded(0)" in pane0

    css_text = (await client.get("/static/css/beaker.css")).text
    assert "-webkit-line-clamp: 2" in css_text
    assert "line-clamp: 2" in css_text

    js_text = (await client.get("/static/js/beaker.js")).text
    assert "isOcrCollapsible(" in js_text
    assert "ocrMaxVisiblePills: 6" in js_text
    assert "visibleOcrTokensFor(" in js_text
    assert "hiddenOcrTokenCountFor(" in js_text

    # 3. Execute actual Alpine footprintPicker methods in Node to verify token filtering, sorting & collapse
    node_bin = shutil.which("node")
    if node_bin:
        node_script = """
        const fs = require("fs");
        const registered = {};
        global.window = {
          addEventListener: () => {},
          beakerInspectorStorageKey: () => "k",
          beakerClearCaptureInspectorState: () => {},
        };
        global.document = { addEventListener: () => {} };
        global.Alpine = {
          data: (name, fn) => { registered[name] = fn; },
        };
        const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
        eval(code);
        document.addEventListener = (ev, cb) => { if (ev === "alpine:init") cb(); };
        // Trigger alpine:init listener captured from beaker.js
        const m = code.match(/document\\.addEventListener\\("alpine:init",\\s*\\(\\)\\s*=>\\s*\\{([\\s\\S]*)\\}\\);\\s*$/);
        if (m) { eval(m[1]); }
        const inst = registered.footprintPicker("", "", 1);
        inst.items = [
          { ocrText: "TL072CP" },
          {
            ocrText:
              "MODEL: :ESP8266MOD: VENDOR: AI-THINKER VERSION: ID: G D0 D1 D8 3V RX TX EN GND VIN RST LoLin NodeMcu CH340G ESP-12E MOD-WIFI-ESP8266 2.4GHz +25dBm",
          },
          { ocrText: "2A572M\\nL072CP" },
        ];
        const prio = inst.parseOcrTokens(
          "MODEL: :ESP8266MOD: VENDOR: AI-THINKER VERSION: ID: G D0 D8 3V RX TX EN GND VIN RST LoLin"
        ).map(t => t.value);
        console.log(JSON.stringify({
          shortCollapsible: inst.isOcrCollapsible(0),
          longCollapsible: inst.isOcrCollapsible(1),
          multilineCollapsible: inst.isOcrCollapsible(2),
          prio,
          visibleCount: inst.visibleOcrTokensFor(1).length,
          hiddenCount: inst.hiddenOcrTokenCountFor(1),
          moreLabel: inst.formatMorePillsLabel(1, "+{count} mehr"),
          tiTokens: inst.parseOcrTokens("2A572M\\nL072CP").map(t => t.value),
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
        assert res["shortCollapsible"] is False
        assert res["longCollapsible"] is True
        assert res["multilineCollapsible"] is True
        assert res["prio"] == ["ESP8266MOD", "AI-THINKER", "LoLin"]
        assert res["visibleCount"] == 6
        assert res["hiddenCount"] >= 2
        assert res["moreLabel"] == f"+{res['hiddenCount']} mehr"
        assert res["tiTokens"][:2] == ["TL072CP", "L072CP"]


