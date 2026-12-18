from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

from fastapi import HTTPException
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy.exc import OperationalError

from app.main import create_app


@pytest.fixture
def error_test_app():
    app = create_app()

    @app.get("/_test/err/401")
    async def _err_401():
        raise HTTPException(status_code=401, detail="Not authenticated")

    @app.get("/_test/err/403")
    async def _err_403():
        raise HTTPException(status_code=403, detail="Missing required permission: item:create")

    @app.get("/_test/err/422")
    async def _err_422(count: int):
        return {"count": count}

    @app.get("/_test/err/500")
    async def _err_500():
        raise RuntimeError("boom")

    @app.get("/_test/err/502")
    async def _err_502():
        raise httpx.ConnectError("upstream refused")

    @app.get("/_test/err/504")
    async def _err_504():
        raise httpx.ReadTimeout("upstream timed out")

    @app.get("/_test/err/db")
    async def _err_db():
        raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    return app


async def test_client_errors_401_403_422_never_emit_system_error(error_test_app) -> None:
    transport = ASGITransport(app=error_test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path, expected_status, expected_code in (
            ("/_test/err/401", 401, "UNAUTHORIZED"),
            ("/_test/err/403", 403, "FORBIDDEN"),
            ("/_test/err/422?count=not_an_int", 422, "VALIDATION_ERROR"),
        ):
            # JSON / Fetch
            r_json = await client.get(path)
            assert r_json.status_code == expected_status
            payload = r_json.json()
            assert payload["error"] is True
            assert payload["error_type"] == "client_error"
            assert payload["code"] == expected_code
            assert isinstance(payload["message"], str) and payload["message"]
            assert isinstance(payload["detail"], str) and payload["detail"]
            assert "HX-Trigger" not in r_json.headers

            # HTMX
            r_htmx = await client.get(path, headers={"HX-Request": "true"})
            assert r_htmx.status_code == expected_status
            assert r_htmx.headers.get("HX-Retarget") == "#global-error-banner-slot"
            assert r_htmx.headers.get("HX-Reswap") == "innerHTML"
            assert "beaker:system-error" not in (r_htmx.headers.get("HX-Trigger") or "")
            assert 'data-error-banner="client-error"' in r_htmx.text
            assert 'data-error-type="client_error"' in r_htmx.text

        # Direct HTML 404 -> clean HTML error page, 403 -> redirect to / with flash cookie
        r_404_html = await client.get("/does-not-exist-404", headers={"Accept": "text/html"})
        assert r_404_html.status_code == 404
        assert 'data-testid="global-error-page"' in r_404_html.text

        r_403_html = await client.get("/_test/err/403", headers={"Accept": "text/html"}, follow_redirects=False)
        assert r_403_html.status_code == 303
        assert r_403_html.headers.get("location") == "/"


async def test_system_errors_500_502_504_db_emit_system_error_and_hx_trigger(error_test_app) -> None:
    transport = ASGITransport(app=error_test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path, expected_status, expected_code in (
            ("/_test/err/500", 500, "INTERNAL_ERROR"),
            ("/_test/err/502", 502, "UPSTREAM_CONNECT_ERROR"),
            ("/_test/err/504", 504, "UPSTREAM_TIMEOUT"),
            ("/_test/err/db", 503, "DATABASE_UNAVAILABLE"),
        ):
            # JSON / Fetch
            r_json = await client.get(path)
            assert r_json.status_code == expected_status
            payload = r_json.json()
            assert payload["error"] is True
            assert payload["error_type"] == "system_error"
            assert payload["code"] == expected_code
            assert isinstance(payload["message"], str) and payload["message"]
            assert isinstance(payload["detail"], str) and payload["detail"]

            # HTMX
            r_htmx = await client.get(path, headers={"HX-Request": "true"})
            assert r_htmx.status_code == expected_status
            assert r_htmx.headers.get("HX-Retarget") == "#global-error-banner-slot"
            assert r_htmx.headers.get("HX-Reswap") == "innerHTML"
            hx_trig = json.loads(r_htmx.headers.get("HX-Trigger", "{}"))
            assert "beaker:system-error" in hx_trig
            assert hx_trig["beaker:system-error"]["code"] == expected_code
            assert isinstance(hx_trig["beaker:system-error"]["message"], str)
            assert 'data-error-banner="system-error"' in r_htmx.text
            assert 'data-testid="global-error-ignore-btn"' in r_htmx.text

        # Direct HTML 500 -> clean HTML error page
        r_500_html = await client.get("/_test/err/500", headers={"Accept": "text/html"})
        assert r_500_html.status_code == 500
        assert 'data-testid="global-error-page"' in r_500_html.text


def test_frontend_error_banners_fetch_htmx_and_guru_ignore_restore() -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary required for JS verification"
    repo_root = Path(__file__).resolve().parents[1]

    js_script = """
    const fs = require("fs");
    const docListeners = {};
    const winListeners = {};
    const makeClassList = (initial = []) => {
      const set = new Set(initial);
      return {
        add: (c) => set.add(c),
        remove: (c) => set.delete(c),
        contains: (c) => set.has(c),
        toggle: (c, f) => (f === undefined ? (set.has(c) ? (set.delete(c), false) : (set.add(c), true)) : (f ? set.add(c) : set.delete(c), Boolean(f))),
      };
    };
    const makeEl = (tag) => {
      const attrs = {};
      const listeners = {};
      const el = {
        tagName: String(tag || "DIV").toUpperCase(),
        id: "",
        className: "",
        hidden: false,
        disabled: false,
        textContent: "",
        innerHTML: "",
        style: {},
        children: [],
        classList: makeClassList(),
        setAttribute(k, v) { attrs[k] = String(v); },
        getAttribute(k) { return k in attrs ? attrs[k] : null; },
        hasAttribute(k) { return k in attrs; },
        removeAttribute(k) { delete attrs[k]; },
        addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
        appendChild(c) { this.children.push(c); return c; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
      };
      return el;
    };

    const guruBar = makeEl("div");
    guruBar.id = "guru-meditation-bar";
    guruBar.hidden = true;
    guruBar.setAttribute("hidden", "hidden");
    const guruCode = makeEl("div");
    guruCode.id = "guru-meditation-code";
    guruBar.querySelector = (sel) => (sel === "[data-guru-code-line]" ? guruCode : null);

    const bannerSlot = makeEl("div");
    bannerSlot.id = "global-error-banner-slot";
    const statusbar = makeEl("div");
    statusbar.id = "global-error-statusbar";
    statusbar.hidden = true;
    statusbar.setAttribute("hidden", "hidden");

    const busyBtn = makeEl("button");
    busyBtn.disabled = true;
    busyBtn.classList = makeClassList(["htmx-request", "is-loading"]);

    let nextFetch = async () => ({
      ok: true,
      status: 200,
      headers: { get: () => "application/json" },
      clone() { return this; },
      json: async () => ({}),
    });

    global.document = {
      readyState: "complete",
      documentElement: {
        getAttribute: (k) => (k === "data-error-style" ? "guru" : null),
        setAttribute: () => {},
      },
      body: { dispatchEvent: () => {}, appendChild: () => {} },
      createElement: makeEl,
      getElementById: (id) => {
        if (id === "guru-meditation-bar") return guruBar;
        if (id === "guru-meditation-code") return guruCode;
        if (id === "global-error-banner-slot") return bannerSlot;
        if (id === "global-error-statusbar") return statusbar;
        if (id === "global-error-banner") return bannerSlot.children[0] || null;
        return null;
      },
      querySelectorAll: (sel) => {
        if (sel === ".htmx-request" || sel.includes("data-htmx-disabled")) return [busyBtn];
        if (sel === "[data-error-banner]") return bannerSlot.children.slice();
        return [];
      },
      addEventListener: (t, fn) => { (docListeners[t] = docListeners[t] || []).push(fn); },
      dispatchEvent: (ev) => { (docListeners[ev.type] || []).forEach((fn) => fn(ev)); },
    };
    global.window = {
      BEAKER_ERROR_BANNER_STYLE: "guru",
      fetch: (...args) => nextFetch(...args),
      addEventListener: (t, fn) => { (winListeners[t] = winListeners[t] || []).push(fn); },
      dispatchEvent: (ev) => { (winListeners[ev.type] || []).forEach((fn) => fn(ev)); },
    };
    global.CustomEvent = function CustomEvent(type, init) {
      this.type = type;
      this.detail = (init && init.detail) || {};
    };
    global.Alpine = { data() {} };

    eval(fs.readFileSync("app/static/js/beaker.js", "utf8"));

    (async () => {
      // 1. 401/422 HTMX errors reset spinner/disabled state and never trigger Guru
      global.document.dispatchEvent({ type: "htmx:responseError", detail: { xhr: { status: 422 } } });
      if (busyBtn.disabled !== false || busyBtn.classList.contains("htmx-request")) {
        throw new Error("Expected busyBtn reset on htmx:responseError");
      }
      if (guruBar.hidden !== true) throw new Error("422 must not trigger Guru");

      // 2. AbortError in fetch must NOT trigger Guru or banner
      const abortErr = new Error("Aborted");
      abortErr.name = "AbortError";
      nextFetch = async () => { throw abortErr; };
      let caughtAbort = false;
      try { await global.window.fetch("/api/items"); } catch (_e) { caughtAbort = true; }
      if (!caughtAbort || guruBar.hidden !== true || bannerSlot.children.length !== 0) {
        throw new Error("AbortError must not trigger Guru or banner");
      }

      // 3. 502 fetch error triggers Guru + global banner, Ignore hides both and shows statusbar chip, Restore brings back
      nextFetch = async () => ({
        ok: false,
        status: 502,
        headers: { get: () => "application/json" },
        clone() { return this; },
        json: async () => ({
          error: true,
          error_type: "system_error",
          code: "UPSTREAM_CONNECT_ERROR",
          message: "Failed to connect to upstream service",
          detail: "ConnectError",
        }),
      });
      await global.window.fetch("/api/items");
      if (guruBar.hidden !== false || bannerSlot.children.length !== 1) {
        throw new Error("Expected 502 fetch to show Guru and banner");
      }

      global.window.ignoreBeakerGlobalError(bannerSlot.children[0]);
      if (guruBar.hidden !== true || statusbar.hidden !== false) {
        throw new Error("Expected Ignore to hide Guru and show statusbar chip");
      }

      global.window.restoreBeakerGlobalError();
      if (guruBar.hidden !== false || statusbar.hidden !== true) {
        throw new Error("Expected Restore to show Guru and hide statusbar chip");
      }
      console.log("ISSUE48_JS_OK");
    })().catch((err) => { console.error(err); process.exit(1); });
    """
    proc = subprocess.run(
        [node_bin, "-e", js_script],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "ISSUE48_JS_OK" in proc.stdout
