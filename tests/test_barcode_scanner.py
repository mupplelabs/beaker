from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService


@pytest.mark.asyncio
async def test_barcode_scanner_wasm_mime_and_template_playsinline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_scanner_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        wasm_resp = await client.get("/static/vendor/barcode-detector/zxing_reader.wasm")
        assert wasm_resp.status_code == 200
        assert wasm_resp.headers.get("content-type", "").startswith("application/wasm")
        assert len(wasm_resp.content) > 100_000

        for asset in (
            "/static/vendor/barcode-detector/ponyfill.mjs",
            "/static/vendor/barcode-detector/zxing-exported.js",
            "/static/js/scanner.js",
        ):
            resp = await client.get(asset)
            assert resp.status_code == 200, f"Failed to load {asset}"

        home_resp = await client.get("/")
        assert home_resp.status_code == 200
        html = home_resp.text
        assert "/static/js/scanner.js" in html
        assert "html5-qrcode" not in html
        assert 'id="beaker-scanner-dialog"' in html
        assert 'id="beaker-qr-reader"' in html
        assert 'data-testid="scanner-mode-switch"' in html
        assert 'data-testid="scanner-mode-qr"' in html
        assert 'data-testid="scanner-mode-barcode"' in html
        assert "beaker-scan-live-badge" in html
        assert "beaker-scan-cam-pill" in html
        assert "playsinline" in html

        capture_resp = await client.get("/items/capture")
        assert capture_resp.status_code == 200
        capture_html = capture_resp.text
        # Inline camera readers must not exist in Literature, Filament, or Capture Barcode tab
        for reader_id in ("filament-barcode-reader", "literature-barcode-reader", "capture-barcode-reader"):
            assert f'id="{reader_id}"' not in capture_html
        # All 3 barcode entry points must exist and wire to the unified global scanner modal
        assert 'data-testid="filament-ean-scan-btn"' in capture_html
        assert 'data-testid="literature-isbn-scan-btn"' in capture_html
        assert 'aria-label="ISBN scannen"' in capture_html
        assert 'id="capture-barcode-camera-btn"' in capture_html
        # Only the single global scanner modal viewport exists
        assert capture_html.count('id="beaker-qr-reader"') == 1
        assert capture_html.count('class="beaker-scan-overlay"') == 1
        assert capture_html.count('class="beaker-scan-box"') == 1

        css_resp = await client.get("/static/css/beaker.css")
        assert css_resp.status_code == 200
        css_text = css_resp.text
        assert "aspect-ratio: 16 / 7" in css_text
        assert "max-height: 220px" in css_text
        assert "object-fit: cover" in css_text
        assert "pointer-events: none" in css_text
        assert "rgba(0, 0, 0, 0.45)" in css_text
        assert ".beaker-scan-box.is-qr" in css_text
        assert "aspect-ratio: 1 / 1" in css_text

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


def test_scanner_js_no_cdn_and_helper_logic() -> None:
    scanner_path = Path("app/static/js/scanner.js")
    scanner_src = scanner_path.read_text(encoding="utf-8")
    assert "https://" not in scanner_src
    assert "http://" not in scanner_src
    assert "jsdelivr" not in scanner_src
    assert "unpkg" not in scanner_src
    assert "/static/vendor/barcode-detector/ponyfill.mjs" in scanner_src
    assert "/static/vendor/barcode-detector/zxing_reader.wasm" in scanner_src

    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to run JS scanner unit tests"

    script = """
    const assert = require("assert");
    const S = require("./app/static/js/scanner.js");

    // 1. EAN-13 / ISBN-13 check digit
    assert.strictEqual(S.isValidEan13("4006381333931"), true);
    assert.strictEqual(S.isValidEan13("9780134685991"), true);
    assert.strictEqual(S.isValidEan13("4006381333932"), false);
    assert.strictEqual(S.isValidEan13("123456789012"), false);
    assert.strictEqual(S.isValidEan13("978013468599X"), false);

    // 2. Centered 85% x 28% ROI crop rectangle (barcode) & centered square (qr)
    const rect = S.computeCropRect(1920, 1080);
    assert.deepStrictEqual(rect, { sx: 144, sy: 389, sw: 1632, sh: 302 });
    const barcodeRect = S.computeCropRectForMode(1920, 1080, "barcode");
    assert.deepStrictEqual(barcodeRect, rect);
    const qrRect = S.computeCropRectForMode(1920, 1080, "qr");
    assert.strictEqual(qrRect.sw, qrRect.sh);
    assert.strictEqual(qrRect.sw, Math.round(1080 * 0.64));
    assert.deepStrictEqual(qrRect, { sx: 615, sy: 195, sw: 691, sh: 691 });

    // 2b. Mode-specific BarcodeDetector formats
    assert.deepStrictEqual(S.getFormatsForMode("qr"), ["qr_code"]);
    assert.deepStrictEqual(S.getFormatsForMode("barcode"), ["ean_13", "ean_8"]);

    // 3. Consensus tracker: 1-frame QR, 2-frame (<=800ms) 1D, invalid EAN-13 rejected
    const tracker = S.createConsensusTracker(800);
    assert.deepStrictEqual(
      tracker.evaluate("BKR:LOC:A1", "qr_code", 1000),
      { code: "BKR:LOC:A1", format: "qr_code" }
    );
    assert.strictEqual(tracker.evaluate("4006381333932", "ean_13", 1100), null);
    assert.strictEqual(tracker.evaluate("4006381333932", "ean_13", 1200), null);

    // Valid EAN-13 requires 2 identical reads within 800ms
    assert.strictEqual(tracker.evaluate("4006381333931", "ean_13", 2000), null);
    // Too late (>800ms) -> resets window, does not confirm yet
    assert.strictEqual(tracker.evaluate("4006381333931", "ean_13", 2900), null);
    // Within 800ms -> confirmed
    assert.deepStrictEqual(
      tracker.evaluate("4006381333931", "ean_13", 3300),
      { code: "4006381333931", format: "ean_13" }
    );

    // 4. openScanner helper dispatches open-qr-modal with options
    assert.strictEqual(typeof S.openScanner, "function");
    let dispatched = null;
    global.CustomEvent = function (name, init) {
      this.type = name;
      this.detail = init && init.detail;
    };
    global.window = {
      dispatchEvent(ev) {
        dispatched = ev;
      },
    };
    const cb = () => {};
    S.openScanner({ mode: "barcode", targetInput: "#literature-isbn-input", onScan: cb });
    assert.strictEqual(dispatched.type, "open-qr-modal");
    assert.strictEqual(dispatched.detail.mode, "barcode");
    assert.strictEqual(dispatched.detail.targetInput, "#literature-isbn-input");
    assert.strictEqual(dispatched.detail.onScan, cb);
    delete global.window;
    delete global.CustomEvent;
    """
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}\n{proc.stdout}"
