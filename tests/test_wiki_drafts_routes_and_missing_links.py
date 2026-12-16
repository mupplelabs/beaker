from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import WikiPage
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    WikiIndexService,
    get_dashboard_widget_loader_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


@pytest.fixture()
async def wiki_ux_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    for guide_name in ("user_guide_en.md", "user_guide_de.md"):
        src_guide = Path(__file__).resolve().parents[1] / "docs" / guide_name
        if src_guide.exists():
            (docs_dir / guide_name).write_text(
                src_guide.read_text(encoding="utf-8"),
                encoding="utf-8",
            )

    db_path = data_dir / "beaker_wiki_drafts_ux.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        await WikiIndexService.sync_all(session)

    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await WikiIndexService.stop_background_watcher()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()


@pytest.mark.asyncio
async def test_wiki_new_return_to_open_redirect_protection_and_templates(
    wiki_ux_client: AsyncClient,
) -> None:
    """
    Verify GET/POST /wiki/new?slug=...&title=...&return_to=... flow, strict open-redirect
    validation, `← Zurück zur Übersicht` (/wiki?overview=1) links, draft recovery banner,
    and `a[data-missing-slug]` attributes in rendered preview & detail pages.
    """
    session_factory = get_session_factory()

    # 1. Create parent note containing a non-existent wikilink [[ESP32]] and [[i2c-bus|I2C Sensor Bus]]
    parent_save = await wiki_ux_client.post(
        "/wiki/save",
        data={
            "title": "Wetterstation Hauptplatine",
            "slug": "wetterstation-platine",
            "page_type": "circuit_note",
            "body": "Mikrocontroller [[ESP32]] kommuniziert über [[i2c-bus|I2C Sensor Bus]].\n",
        },
        follow_redirects=False,
    )
    assert parent_save.status_code == 303
    assert parent_save.headers["location"] == "/wiki/wetterstation-platine?saved=1"

    # 2. Detail view (/wiki/{slug}) renders `← Zurück zur Übersicht` (/wiki?overview=1),
    #    main nav attributes, and `a[data-missing-slug]` links with `return_to`
    detail_resp = await wiki_ux_client.get("/wiki/wetterstation-platine")
    assert detail_resp.status_code == 200
    dhtml = detail_resp.text
    assert 'id="sidebar-nav-wiki"' in dhtml
    assert 'data-wiki-main-nav="true"' in dhtml
    assert 'href="/wiki?overview=1"' in dhtml
    assert 'data-wiki-overview-link="true"' in dhtml
    assert "← Zurück zur Übersicht" in dhtml
    assert 'data-missing-slug="esp32"' in dhtml
    assert 'data-missing-label="ESP32"' in dhtml
    assert 'data-missing-slug="i2c-bus"' in dhtml
    assert 'data-missing-label="I2C Sensor Bus"' in dhtml
    assert "return_to=wetterstation-platine" in dhtml

    # 3. Live preview (/wiki/preview) renders `a[data-missing-slug]` + `data-missing-label`
    preview_resp = await wiki_ux_client.post(
        "/wiki/preview",
        data={"body": "Test mit [[ESP32]] und [[spi-flash|SPI Flash]]."},
    )
    assert preview_resp.status_code == 200
    phtml = preview_resp.text
    assert 'data-missing-slug="esp32"' in phtml
    assert 'data-missing-label="ESP32"' in phtml
    assert ">ESP32 +</a>" in phtml
    assert 'data-missing-slug="spi-flash"' in phtml
    assert 'data-missing-label="SPI Flash"' in phtml
    assert ">SPI Flash +</a>" in phtml

    # 4. Edit view (/wiki/{slug}/edit) & Overview (/wiki?overview=1) render expected UX markers
    edit_resp = await wiki_ux_client.get("/wiki/wetterstation-platine/edit")
    assert edit_resp.status_code == 200
    ehtml = edit_resp.text
    assert 'href="/wiki?overview=1"' in ehtml
    assert "← Zurück zur Übersicht" in ehtml
    assert 'data-draft-slug="wetterstation-platine"' in ehtml
    assert '@input.debounce.300ms="persistDraft()"' in ehtml
    assert 'data-testid="wiki-draft-restored-banner"' in ehtml
    assert "Ungespeicherter Entwurf wiederhergestellt" in ehtml
    assert "Änderungen verwerfen" in ehtml
    assert 'data-testid="wiki-missing-link-dialog"' in ehtml
    assert "In neuem Tab anlegen" in ehtml

    overview_resp = await wiki_ux_client.get("/wiki?overview=1")
    assert overview_resp.status_code == 200
    assert 'data-wiki-overview-reset="true"' in overview_resp.text

    # 5. GET /wiki/new?slug=esp32&title=ESP32&return_to=wetterstation-platine
    new_with_ret = await wiki_ux_client.get(
        "/wiki/new?slug=esp32&title=ESP32&return_to=wetterstation-platine"
    )
    assert new_with_ret.status_code == 200
    nhtml = new_with_ret.text
    assert 'action="/wiki/new"' in nhtml
    assert 'name="return_to" value="wetterstation-platine"' in nhtml
    assert 'id="wiki-title-input"' in nhtml and 'value="ESP32"' in nhtml
    assert 'id="wiki-slug-input"' in nhtml and 'value="esp32"' in nhtml
    assert 'id="wiki-cancel-btn"' in nhtml and 'href="/wiki/wetterstation-platine"' in nhtml
    assert "← Zurück zur Übersicht" in nhtml

    # 6. POST /wiki/new with valid `return_to` creates the note and redirects back to `return_to`
    create_child = await wiki_ux_client.post(
        "/wiki/new",
        data={
            "title": "ESP32",
            "slug": "esp32",
            "page_type": "reference",
            "body": "Dual-core Xtensa LX6 MCU mit Wi-Fi & BLE.",
            "return_to": "wetterstation-platine",
        },
        follow_redirects=False,
    )
    assert create_child.status_code == 303
    assert create_child.headers["location"] == "/wiki/wetterstation-platine?saved=1"

    async with session_factory() as session:
        esp32_pg = await session.get(WikiPage, "esp32")
        assert esp32_pg is not None
        assert esp32_pg.title == "ESP32"

    # Also test JSON fetch save (`Accept: application/json`) used by "Speichern & „<Label>“ anlegen"
    json_save = await wiki_ux_client.post(
        "/wiki/new",
        data={
            "title": "BME280 Sensor",
            "slug": "bme280-sensor",
            "page_type": "reference",
            "body": "Temperatur, Luftfeuchte & Luftdruck.",
        },
        headers={"Accept": "application/json"},
    )
    assert json_save.status_code == 200
    jdata = json_save.json()
    assert jdata["ok"] is True
    assert jdata["slug"] == "bme280-sensor"

    # 7. Open-Redirect validation on GET /wiki/new and POST /wiki/new
    malicious_targets = [
        "https://evil.example/phish",
        "http://evil.example",
        "//evil.example/path",
        "/admin",
        "/wiki/wetterstation-platine",
        "../admin",
        "..%2fadmin",
        "javascript:alert(1)",
        "evil.com",
        "\\evil.example",
        "new",
        "save",
    ]
    for idx, bad_return in enumerate(malicious_targets):
        bad_get = await wiki_ux_client.get(
            "/wiki/new",
            params={"slug": f"safe-target-{idx}", "title": "Safe Target", "return_to": bad_return},
        )
        assert bad_get.status_code == 200
        assert 'name="return_to" value=""' in bad_get.text
        assert 'href="/wiki?overview=1"' in bad_get.text

        bad_post = await wiki_ux_client.post(
            "/wiki/new",
            data={
                "title": f"Safe Note {idx}",
                "slug": f"safe-note-{idx}",
                "body": "Content.",
                "return_to": bad_return,
            },
            follow_redirects=False,
        )
        assert bad_post.status_code == 303
        assert bad_post.headers["location"] == f"/wiki/safe-note-{idx}?saved=1"


def test_wiki_client_route_memory_autodraft_recovery_and_missing_wikilink_dialog() -> None:
    """
    Execute real client logic in `app/static/js/beaker.js` to verify:
    1. `beaker:wiki:last_route` (including `AUTH_MODE=local` user scope), main nav click redirect,
       active-route no-op, open-redirect validation, and `/wiki?overview=1` reset.
    2. `isDirty` tracking across all 6 editor fields, `beaker:wiki:draft:<slug|new>` persistence,
       leaving & returning draft restoration + live preview refresh, `beforeunload`, discard, cancel & save cleanup.
    3. Lossless click handling on `a[data-missing-slug]` when `isDirty === false` vs `isDirty === true`
       (Save & create, Open in new tab, Cancel).
    """
    osascript_bin = shutil.which("osascript")
    node_bin = shutil.which("node")
    if not node_bin and not osascript_bin:
        pytest.skip("No local JS runtime (node/osascript) available")

    beaker_js = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "beaker.js"
    ).read_text(encoding="utf-8")

    js_harness = f"""
    function check(cond, msg) {{
      if (!cond) throw new Error("Assertion failed: " + msg);
    }}

    const storageMap = new Map();
    const mockLocalStorage = {{
      getItem(k) {{ return storageMap.has(k) ? storageMap.get(k) : null; }},
      setItem(k, v) {{ storageMap.set(String(k), String(v)); }},
      removeItem(k) {{ storageMap.delete(String(k)); }},
      clear() {{ storageMap.clear(); }}
    }};

    let assignedUrls = [];
    let openedTabs = [];
    let beforeUnloadListeners = [];
    let fetchCalls = [];
    let nextSaveResponseSlug = "parent-note";
    let bodyAttrs = {{ "data-auth-mode": "disabled", "data-current-user": "admin", "data-kiosk-idle-active": "false" }};
    let overviewResetDomPresent = false;
    let elementsById = {{}};
    let queryMap = {{}};

    const window = {{
      localStorage: mockLocalStorage,
      BEAKER_I18N: {{
        wiki: {{
          missing_link_save_and_create: 'Speichern & „{{label}}“ anlegen'
        }}
      }},
      location: {{
        pathname: "/",
        search: "",
        href: "/",
        assign(url) {{
          assignedUrls.push(url);
          const qIdx = url.indexOf("?");
          this.pathname = qIdx >= 0 ? url.slice(0, qIdx) : url;
          this.search = qIdx >= 0 ? url.slice(qIdx) : "";
          this.href = url;
        }}
      }},
      open(url, target, rel) {{
        openedTabs.push({{ url, target, rel }});
        return null;
      }},
      fetch: async function(url, opts) {{
        fetchCalls.push({{ url, opts: opts || {{}} }});
        if (url === "/wiki/preview") {{
          return {{
            ok: true,
            async text() {{ return '<div class="wiki-prose"><p>Preview Updated</p></div>'; }}
          }};
        }}
        if (url === "/wiki/save" || url === "/wiki/new") {{
          return {{
            ok: true,
            async json() {{ return {{ ok: true, slug: nextSaveResponseSlug }}; }}
          }};
        }}
        return {{ ok: false, async json() {{ return {{}}; }}, async text() {{ return ""; }} }};
      }},
      addEventListener(type, fn) {{
        if (type === "beforeunload") beforeUnloadListeners.push(fn);
      }},
      matchMedia() {{ return {{ matches: false, addEventListener() {{}} }}; }}
    }};

    const docListeners = {{}};
    const document = {{
      addEventListener(ev, fn) {{ (docListeners[ev] = docListeners[ev] || []).push(fn); }},
      querySelectorAll() {{ return []; }},
      querySelector(sel) {{
        if (sel === '[data-wiki-overview-reset="true"]') {{
          return overviewResetDomPresent ? {{}} : null;
        }}
        return queryMap[sel] || null;
      }},
      getElementById(id) {{ return elementsById[id] || null; }},
      body: {{
        addEventListener() {{}},
        getAttribute(name) {{ return Object.prototype.hasOwnProperty.call(bodyAttrs, name) ? bodyAttrs[name] : null; }}
      }},
      documentElement: {{ getAttribute() {{ return "light"; }}, setAttribute() {{}}, removeAttribute() {{}} }}
    }};

    const Alpine = {{
      data(name, factory) {{ window["__alpine_" + name] = factory; }}
    }};

    {beaker_js}
    (docListeners["alpine:init"] || []).forEach((fn) => fn());

    // =========================================================================
    // PART 1: `last_route` Persistence, User Scope, Nav Redirect & Overview Reset
    // =========================================================================
    window.location.pathname = "/wiki/ne555-timer";
    window.location.search = "?saved=1";
    window.syncBeakerWikiCurrentLocation();
    check(
      mockLocalStorage.getItem("beaker:wiki:last_route") === "/wiki/ne555-timer",
      "Detail view strips ?saved=1 and stores /wiki/ne555-timer"
    );

    window.location.pathname = "/wiki/ne555-timer/edit";
    window.location.search = "";
    window.syncBeakerWikiCurrentLocation();
    check(
      mockLocalStorage.getItem("beaker:wiki:last_route") === "/wiki/ne555-timer/edit",
      "Edit view stores /wiki/ne555-timer/edit"
    );

    // Already on /wiki/ne555-timer/edit -> clicking main nav does NOT re-redirect to itself
    assignedUrls = [];
    let navEvSame = {{ defaultPrevented: false, button: 0, preventDefault() {{ this.defaultPrevented = true; }} }};
    check(window.handleBeakerWikiMainNavClick(navEvSame) === false, "No redirect when already active");
    check(assignedUrls.length === 0, "No location.assign when already active");

    // Leave /wiki to /inventory -> click main nav `Wiki / Notizen` -> redirects to /wiki/ne555-timer/edit
    window.location.pathname = "/inventory";
    window.location.search = "?domain=electronics";
    let navEvFromInv = {{ defaultPrevented: false, button: 0, preventDefault() {{ this.defaultPrevented = true; }} }};
    check(window.handleBeakerWikiMainNavClick(navEvFromInv) === true, "Redirects from /inventory");
    check(navEvFromInv.defaultPrevented === true, "preventDefault called on nav click");
    check(assignedUrls[0] === "/wiki/ne555-timer/edit", "Navigated back to /wiki/ne555-timer/edit");

    // Overview reset (/wiki?overview=1) overwrites last_route to /wiki
    window.location.pathname = "/wiki";
    window.location.search = "?overview=1";
    window.syncBeakerWikiCurrentLocation();
    check(mockLocalStorage.getItem("beaker:wiki:last_route") === "/wiki", "Overview resets last_route to /wiki");

    window.location.pathname = "/inventory";
    window.location.search = "";
    assignedUrls = [];
    let navEvAfterReset = {{ defaultPrevented: false, button: 0, preventDefault() {{ this.defaultPrevented = true; }} }};
    check(window.handleBeakerWikiMainNavClick(navEvAfterReset) === false, "Opens overview after reset");
    check(assignedUrls.length === 0, "Allows default href=/wiki after overview reset");

    // Tampered open-redirect in localStorage must be ignored
    mockLocalStorage.setItem("beaker:wiki:last_route", "https://evil.example/wiki");
    let navEvEvil = {{ defaultPrevented: false, button: 0, preventDefault() {{ this.defaultPrevented = true; }} }};
    check(window.handleBeakerWikiMainNavClick(navEvEvil) === false, "Rejects external URL in last_route");

    // AUTH_MODE=local user scoping
    bodyAttrs["data-auth-mode"] = "local";
    bodyAttrs["data-current-user"] = "ada";
    window.location.pathname = "/wiki/new";
    window.location.search = "";
    window.syncBeakerWikiCurrentLocation();
    check(mockLocalStorage.getItem("beaker:wiki:last_route:ada") === "/wiki/new", "Scoped key for user ada");

    bodyAttrs["data-current-user"] = "grace";
    check(window.getBeakerWikiLastRoute() === "", "User grace does not inherit ada's last_route");
    bodyAttrs["data-auth-mode"] = "disabled";

    // =========================================================================
    // PART 2: Editor Auto-Draft, Leaving & Returning Recovery, Discard, Cancel & Save
    // =========================================================================
    function mountEditorDom(opts) {{
      beforeUnloadListeners = [];
      const rootAttrs = {{
        "data-original-slug": opts.originalSlug || "",
        "data-draft-slug": opts.draftSlug || opts.originalSlug || "new",
        "data-return-to": opts.returnTo || ""
      }};
      const rootEl = {{
        getAttribute(k) {{ return rootAttrs[k] || ""; }},
        querySelector(sel) {{
          if (sel === "#wiki-editor-form") return elementsById["wiki-editor-form"];
          return null;
        }}
      }};
      elementsById = {{
        "wiki-editor-form": {{
          getAttribute(k) {{ return k === "action" ? (opts.originalSlug ? "/wiki/save" : "/wiki/new") : ""; }}
        }},
        "wiki-title-input": {{ value: opts.title || "" }},
        "wiki-type-select": {{
          value: opts.category || "general",
          options: [{{ value: "general" }}, {{ value: "circuit_note" }}, {{ value: "reference" }}]
        }},
        "wiki-slug-input": {{ value: opts.slug || "" }},
        "wiki-tags-input": {{ value: opts.tags || "" }},
        "wiki-sources-input": {{ value: opts.sources || "" }},
        "wiki-markdown-textarea": {{
          value: opts.content || "",
          selectionStart: 0,
          selectionEnd: 0,
          addEventListener() {{}},
          focus() {{}},
          setRangeText(rep, s, e) {{ this.value = this.value.slice(0, s) + rep + this.value.slice(e); }},
          setSelectionRange(s, e) {{ this.selectionStart = s; this.selectionEnd = e; }}
        }},
        "wiki-live-preview-body": {{ innerHTML: opts.initialPreview || "" }}
      }};
      queryMap = {{
        ".wiki-editor-root": rootEl,
        '#wiki-editor-form input[name="original_slug"]': {{ value: opts.originalSlug || "" }},
        '#wiki-editor-form input[name="return_to"]': {{ value: opts.returnTo || "" }},
        '#wiki-editor-form input[name="linked_item_ids"]': {{ value: "" }},
        '#wiki-editor-form input[name="linked_project_ids"]': {{ value: "" }},
        '#wiki-editor-form input[name="linked_location_ids"]': {{ value: "" }}
      }};
      const ed = window.__alpine_wikiEditor();
      ed.$root = rootEl;
      ed.$refs = {{
        categorySelect: elementsById["wiki-type-select"],
        mdTextarea: elementsById["wiki-markdown-textarea"],
        previewTarget: elementsById["wiki-live-preview-body"],
        missingLinkDialog: {{
          dataset: {{
            saveCreateTpl: 'Speichern & „{{label}}“ anlegen',
            errEmptyTitle: "Bitte gib einen Titel für die Notiz ein.",
            errSaveFailed: "Notiz konnte nicht gespeichert werden."
          }}
        }}
      }};
      ed.$nextTick = (cb) => cb();
      ed.init();
      return ed;
    }}

    mockLocalStorage.clear();
    fetchCalls = [];

    // Open /wiki/ne555-timer/edit, modify fields, persist draft, and simulate leaving /wiki
    let editor1 = mountEditorDom({{
      originalSlug: "ne555-timer",
      draftSlug: "ne555-timer",
      title: "NE555 Timer",
      category: "circuit_note",
      slug: "ne555-timer",
      tags: "timer",
      sources: "TI Datasheet",
      content: "Original body."
    }});
    check(editor1.isDirty === false, "Clean on initial load");
    check(editor1.draftRestored === false, "No draft banner on clean load");

    elementsById["wiki-title-input"].value = "NE555 Precision Timer";
    elementsById["wiki-tags-input"].value = "timer, astable";
    elementsById["wiki-markdown-textarea"].value = "Updated body with [[ESP32]].";
    editor1.onEditorFormInput();
    check(editor1.isDirty === true, "isDirty true immediately on edit");

    // beforeunload must block unload while isDirty === true
    let unloadEv = {{ prevented: false, returnValue: undefined, preventDefault() {{ this.prevented = true; }} }};
    beforeUnloadListeners[0](unloadEv);
    check(unloadEv.prevented === true && unloadEv.returnValue === "", "beforeunload blocks dirty unload and flushes draft");

    const rawDraft = mockLocalStorage.getItem("beaker:wiki:draft:ne555-timer");
    check(!!rawDraft, "Draft persisted under beaker:wiki:draft:ne555-timer");
    const parsedDraft = JSON.parse(rawDraft);
    check(parsedDraft.title === "NE555 Precision Timer", "Draft title saved");
    check(parsedDraft.category === "circuit_note", "Draft category saved");
    check(parsedDraft.slug === "ne555-timer", "Draft slug saved");
    check(parsedDraft.tags === "timer, astable", "Draft tags saved");
    check(parsedDraft.sources === "TI Datasheet", "Draft sources saved");
    check(parsedDraft.content === "Updated body with [[ESP32]].", "Draft content saved");
    check(typeof parsedDraft.savedAt === "string" && parsedDraft.savedAt.length > 10, "Draft savedAt timestamp saved");

    // Simulate returning to /wiki/ne555-timer/edit (server still renders original saved values!)
    fetchCalls = [];
    let editorRestored = mountEditorDom({{
      originalSlug: "ne555-timer",
      draftSlug: "ne555-timer",
      title: "NE555 Timer",
      category: "circuit_note",
      slug: "ne555-timer",
      tags: "timer",
      sources: "TI Datasheet",
      content: "Original body."
    }});
    check(editorRestored.draftRestored === true, "Restored draft shows info banner");
    check(editorRestored.isDirty === true, "Restored draft marks editor dirty");
    check(elementsById["wiki-title-input"].value === "NE555 Precision Timer", "Title restored from draft");
    check(elementsById["wiki-tags-input"].value === "timer, astable", "Tags restored from draft");
    check(elementsById["wiki-markdown-textarea"].value === "Updated body with [[ESP32]].", "Body restored from draft");
    check(fetchCalls.some((c) => c.url === "/wiki/preview"), "Live preview refreshed immediately on draft restore");

    // Clicking "Änderungen verwerfen" clears draft, restores initial server values, hides banner
    editorRestored.discardDraft();
    check(mockLocalStorage.getItem("beaker:wiki:draft:ne555-timer") === null, "Draft deleted on discard");
    check(editorRestored.draftRestored === false && editorRestored.isDirty === false, "Banner hidden and clean after discard");
    check(elementsById["wiki-title-input"].value === "NE555 Timer", "Title reverted to initial");
    check(elementsById["wiki-markdown-textarea"].value === "Original body.", "Content reverted to initial");

    // Verify /wiki/new draft key `beaker:wiki:draft:new` and cleanup on Submit & Cancel
    let newEditor = mountEditorDom({{ originalSlug: "", draftSlug: "new", title: "", content: "" }});
    elementsById["wiki-title-input"].value = "Fresh Note";
    elementsById["wiki-markdown-textarea"].value = "Draft markdown";
    newEditor.persistDraft();
    check(mockLocalStorage.getItem("beaker:wiki:draft:new") !== null, "Saved under beaker:wiki:draft:new");

    newEditor.onCancelEdit();
    check(mockLocalStorage.getItem("beaker:wiki:draft:new") === null, "Draft deleted on Cancel");

    elementsById["wiki-title-input"].value = "Saved Note";
    newEditor.persistDraft();
    check(mockLocalStorage.getItem("beaker:wiki:draft:new") !== null, "Re-saved draft");
    newEditor.onEditorSubmit();
    check(mockLocalStorage.getItem("beaker:wiki:draft:new") === null, "Draft deleted on Save submit");
    let unloadAfterSave = {{ prevented: false, preventDefault() {{ this.prevented = true; }} }};
    beforeUnloadListeners[0](unloadAfterSave);
    check(unloadAfterSave.prevented === false, "beforeunload disabled on regular save");

    // =========================================================================
    // PART 3: Lossless Click on Missing Wikilinks (`a[data-missing-slug]`)
    // =========================================================================
    function makeMissingLinkClickEvent(slug, label) {{
      const anchor = {{
        textContent: label + " +",
        getAttribute(attr) {{
          if (attr === "data-missing-slug") return slug;
          if (attr === "data-missing-label") return label;
          return null;
        }}
      }};
      return {{
        button: 0,
        metaKey: false,
        ctrlKey: false,
        shiftKey: false,
        altKey: false,
        defaultPrevented: false,
        preventDefault() {{ this.defaultPrevented = true; }},
        target: {{
          closest(sel) {{ return sel === "a[data-missing-slug]" ? anchor : null; }}
        }}
      }};
    }}

    // 3a. When isDirty === false (and note already exists): navigate directly with return_to
    assignedUrls = [];
    let cleanEditor = mountEditorDom({{
      originalSlug: "parent-note",
      draftSlug: "parent-note",
      title: "Parent Note",
      content: "See [[ESP32]]."
    }});
    let clickClean = makeMissingLinkClickEvent("esp32", "ESP32");
    cleanEditor.onPreviewClick(clickClean);
    check(clickClean.defaultPrevented === true, "Intercepted missing wikilink click");
    check(cleanEditor.missingLinkDialogOpen === false, "No dialog when clean");
    check(
      assignedUrls[0] === "/wiki/new?slug=esp32&title=ESP32&return_to=parent-note",
      "Navigated directly with slug, title, and return_to when clean: got " + assignedUrls[0]
    );

    // 3b. When isDirty === true: open 3-option dialog!
    assignedUrls = [];
    openedTabs = [];
    elementsById["wiki-markdown-textarea"].value = "Unsaved edits mentioning [[ESP32]].";
    cleanEditor.persistDraft();
    check(cleanEditor.isDirty === true, "Editor is now dirty");

    let clickDirty = makeMissingLinkClickEvent("esp32", "ESP32");
    cleanEditor.onPreviewClick(clickDirty);
    check(clickDirty.defaultPrevented === true, "Intercepted dirty missing wikilink click");
    check(cleanEditor.missingLinkDialogOpen === true, "Opened missing-link dialog when dirty");
    check(cleanEditor.formatMissingSaveLabel() === 'Speichern & „ESP32“ anlegen', "Formatted Option 1 label");
    check(assignedUrls.length === 0, "Did not navigate yet");

    // Option 3: Cancel -> stays in editor, keeps draft
    cleanEditor.closeMissingLinkDialog();
    check(cleanEditor.missingLinkDialogOpen === false, "Dialog closed on cancel");
    check(cleanEditor.isDirty === true, "Still dirty after cancel");
    check(mockLocalStorage.getItem("beaker:wiki:draft:parent-note") !== null, "Draft preserved on cancel");

    // Option 2: Create in new tab -> opens /wiki/new?slug=esp32&title=ESP32 in _blank, keeps editor & draft untouched
    cleanEditor.onPreviewClick(makeMissingLinkClickEvent("esp32", "ESP32"));
    cleanEditor.openMissingLinkInNewTab();
    check(cleanEditor.missingLinkDialogOpen === false, "Dialog closed after opening new tab");
    check(openedTabs.length === 1, "window.open called once");
    check(openedTabs[0].url === "/wiki/new?slug=esp32&title=ESP32", "New tab URL has slug and title");
    check(openedTabs[0].target === "_blank", "Opened in _blank tab");
    check(cleanEditor.isDirty === true, "Current editor remains dirty");
    check(mockLocalStorage.getItem("beaker:wiki:draft:parent-note") !== null, "Current draft remains untouched");

    // Option 1: Save & create "<Label>" -> saves via fetch, clears draft, navigates with return_to=<saved_slug>
    nextSaveResponseSlug = "parent-note";
    cleanEditor.onPreviewClick(makeMissingLinkClickEvent("esp32", "ESP32"));
    await cleanEditor.saveAndCreateMissingLink();
    check(mockLocalStorage.getItem("beaker:wiki:draft:parent-note") === null, "Parent draft cleared after saveAndCreate");
    check(cleanEditor.isDirty === false, "isDirty cleared after saveAndCreate");
    check(cleanEditor.missingLinkDialogOpen === false, "Dialog closed after saveAndCreate");
    check(
      assignedUrls[0] === "/wiki/new?slug=esp32&title=ESP32&return_to=parent-note",
      "Navigated to /wiki/new with return_to=parent-note after saving: got " + assignedUrls[0]
    );
    """

    if node_bin:
        js_runner = f"(async () => {{ {js_harness} }})().catch((err) => {{ console.error(err); process.exit(1); }});"
        cmd = [node_bin, "-e", js_runner]
    else:
        cmd = [osascript_bin, "-l", "JavaScript", "-e", f"(async () => {{ {js_harness} }})();"]

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"JS harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
