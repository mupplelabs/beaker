from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import dispose_engine, init_db
from app.main import create_app


@pytest.mark.asyncio
async def test_barcode_scanner_wasm_mime_and_template_playsinline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "beaker_scanner_test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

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
        assert 'id="beaker-qr-reader"' in html
        assert "playsinline" in html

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

    // 2. Centered 85% x 28% ROI crop rectangle
    const rect = S.computeCropRect(1920, 1080);
    assert.deepStrictEqual(rect, { sx: 144, sy: 389, sw: 1632, sh: 302 });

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
    """
    proc = subprocess.run(
        [node_bin, "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\n{proc.stderr}\n{proc.stdout}"
