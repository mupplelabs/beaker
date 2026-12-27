from __future__ import annotations

import asyncio
import os
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Item,
    ItemStock,
    Project,
    StorageLocation,
    SystemSetting,
    User,
    WikiPage,
)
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
async def wiki_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    for guide_name in ("user_guide_en.md", "user_guide_de.md", "plugin_dev_en.md", "plugin_dev_de.md"):
        src_guide = Path(__file__).resolve().parents[1] / "docs" / guide_name
        if src_guide.exists():
            (docs_dir / guide_name).write_text(src_guide.read_text(encoding="utf-8"), encoding="utf-8")

    db_path = data_dir / "beaker_lmwiki_obsidian.db"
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


async def test_wiki_background_watcher_incremental_mtime_size_and_admin_setting(
    wiki_client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    settings = get_settings()

    # 1. Verify /admin?tab=general renders wiki_sync_interval_seconds with default 60s
    admin_resp = await wiki_client.get("/admin?tab=general")
    assert admin_resp.status_code == 200
    assert 'name="wiki_sync_interval_seconds"' in admin_resp.text
    assert 'id="kiosk-wiki-sync-sec"' in admin_resp.text
    assert 'value="60"' in admin_resp.text

    # 2. Update wiki_sync_interval_seconds via /admin/settings/kiosk form POST to 1s
    save_cfg = await wiki_client.post(
        "/admin/settings/kiosk",
        data={
            "label_default_format": "62x29mm",
            "kiosk_default_locale": "de",
            "kiosk_auto_logout_seconds": "120",
            "wiki_sync_interval_seconds": "1",
        },
        headers={"HX-Request": "true"},
    )
    assert save_cfg.status_code == 200
    assert 'value="1"' in save_cfg.text

    async with session_factory() as session:
        setting_row = await session.get(SystemSetting, "wiki_sync_interval_seconds")
        assert setting_row is not None
        assert int(setting_row.value_json) == 1
        assert await WikiIndexService.get_sync_interval_seconds(session) == 1

    # 3. Verify incremental mtime + size check on ./data/wiki/*.md and docs/user_guide_{en,de}.md
    note_path = settings.wiki_dir / "incremental-probe.md"
    note_path.write_text(
        "---\ntitle: Incremental Probe v1\ntype: circuit_note\n---\nShort body.\n",
        encoding="utf-8",
    )

    async with session_factory() as session:
        first_sync = await WikiIndexService.sync_all(session)
        assert first_sync["synced_pages"] == 1
        assert first_sync["synced_guides"] == 0  # Already indexed during fixture bootstrap

        # Unchanged mtime & size -> 0 re-reads / 0 DB writes
        second_sync = await WikiIndexService.sync_all(session)
        assert second_sync["synced_pages"] == 0
        assert second_sync["synced_guides"] == 0

    # Pin mtime_ns while changing byte size -> size check MUST detect change & re-index!
    orig_stat = note_path.stat()
    note_path.write_text(
        "---\ntitle: Incremental Probe v2 Expanded\ntype: circuit_note\n---\nMuch longer body content with extra tokens.\n",
        encoding="utf-8",
    )
    os.utime(note_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    async with session_factory() as session:
        size_changed_sync = await WikiIndexService.sync_all(session)
        assert size_changed_sync["synced_pages"] == 1
        updated_pg = await session.get(WikiPage, "incremental-probe")
        assert updated_pg is not None
        assert updated_pg.title == "Incremental Probe v2 Expanded"

    # 4. Start periodic background asyncio watcher (1s interval) and drop a file on disk
    WikiIndexService.start_background_watcher()
    assert WikiIndexService.is_background_watcher_running() is True

    bg_file = settings.wiki_dir / "watcher-dropped-note.md"
    bg_file.write_text(
        "---\ntitle: Background Watcher Auto Indexed\ntype: guide\ntags: [async, watcher]\n---\n"
        "Indexed automatically in the background without manual sync click.\n",
        encoding="utf-8",
    )

    indexed_page: WikiPage | None = None
    for _ in range(25):
        await asyncio.sleep(0.1)
        async with session_factory() as session:
            indexed_page = await session.get(WikiPage, "watcher-dropped-note")
            if indexed_page is not None:
                break
    assert indexed_page is not None
    assert indexed_page.title == "Background Watcher Auto Indexed"

    # 5. Setting wiki_sync_interval_seconds = 0 disables background sync ticks
    disable_resp = await wiki_client.post(
        "/api/admin/settings",
        json={"settings": {"wiki_sync_interval_seconds": 0}},
    )
    assert disable_resp.status_code == 200
    assert disable_resp.json()["runtime"]["wiki_sync_interval_seconds"] == 0

    disabled_tick = await WikiIndexService.run_background_sync_once()
    assert disabled_tick is None

    await WikiIndexService.stop_background_watcher()
    assert WikiIndexService.is_background_watcher_running() is False


async def test_lmwiki_obsidian_sidebar_snippets_zero_hit_fallback_home_and_reader(
    wiki_client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    settings = get_settings()

    # Seed component, location (with Pick-by-Light), and project
    async with session_factory() as session:
        loc = StorageLocation(
            name="Labor Regal B2",
            code="BKR:LOC:202",
            hardware_config={"box": 2, "leds": "3,4", "color": "#10b981"},
        )
        session.add(loc)
        await session.flush()

        item = Item(
            plugin_type="electronics",
            code="BKR:ITEM:358",
            name="LM358 Dual Op-Amp",
            unit="pcs",
            min_quantity=3.0,
            attributes={"mpn": "LM358N", "package": "DIP-8"},
        )
        session.add(item)
        await session.flush()
        assert loc.id is not None and item.id is not None

        session.add(ItemStock(item_id=item.id, storage_location_id=loc.id, quantity=22.0))

        admin_user = (await session.execute(select(User).order_by(User.id.asc()))).scalars().first()
        assert admin_user is not None and admin_user.id is not None
        proj = Project(
            name="Vorverstaerker Rev 2",
            description="Low-noise bench preamp",
            owner_user_id=admin_user.id,
            visibility="public",
        )
        session.add(proj)
        await session.commit()
        await session.refresh(loc)
        await session.refresh(item)
        await session.refresh(proj)
        loc_id, item_id, proj_id = int(loc.id), int(item.id), int(proj.id)

    # 0. Startansicht WITHOUT custom notes (0 files in ./data/wiki/*.md):
    #    - Strictly ONE "+ Neue Notiz" button on the entire /wiki view (top-right header only)
    #    - Calm two-line sidebar hint without redundant button
    #    - Clean empty Wiki home state linking to /help (User Guide is decoupled from /wiki)
    empty_home_resp = await wiki_client.get("/wiki")
    assert empty_home_resp.status_code == 200
    ehtml = empty_home_resp.text
    assert 'id="wiki-new-note-btn"' in ehtml
    assert ehtml.count('href="/wiki/new"') == 1
    assert 'data-testid="wiki-empty-first-use"' in ehtml
    assert (
        "Noch keine eigenen Notizen. Lege oben rechts eine Notiz an oder ziehe eine .md-Datei hierher."
        in ehtml
    )
    assert 'data-testid="wiki-home-empty"' in ehtml
    assert 'data-testid="wiki-home-help-link"' in ehtml
    assert 'href="/help"' in ehtml
    assert 'data-testid="wiki-home-recent"' not in ehtml
    assert 'data-testid="wiki-home-user-guide"' not in ehtml

    # Create two cross-linked notes with Callouts, Syntax Code Block, Interactive Checklist & Entities
    resp1 = await wiki_client.post(
        "/wiki/save",
        data={
            "title": "LM358 Messverstaerker Schaltung",
            "page_type": "circuit_note",
            "tags": "opamp, analog",
            "sources": "TI LM358 Application Note",
            "body": (
                "> [!WARNING] Versorgungsspannung pruefen\n"
                "> Vor dem Einschalten Polaritaet an Pin 8 und Pin 4 kontrollieren.\n\n"
                f"Bauteil [[item:{item_id}|LM358 Op-Amp]] aus [[loc:{loc_id}]] fuer [[project:{proj_id}]].\n"
                "Kalibrierung siehe [[netzteil-reparatur]].\n\n"
                "```python\n"
                "# Gain calculation\n"
                "def calc_gain(rf: float, rin: float) -> float:\n"
                "    return 1.0 + (rf / rin)\n"
                "```\n\n"
                "- [x] Offset gemessen\n"
                "- [ ] Frequenzgang bis 20 kHz pruefen\n"
            ),
        },
        follow_redirects=False,
    )
    assert resp1.status_code == 303

    resp2 = await wiki_client.post(
        "/wiki/save",
        data={
            "title": "Labornetzteil Ripple Reparatur",
            "slug": "netzteil-reparatur",
            "page_type": "repair_log",
            "tags": "psu, elko",
            "body": (
                "> [!TIP] ESR-Messung\n"
                "> Ladeelko C14 getauscht, Restwelligkeit unter 2 mVpp.\n\n"
                "Getestet mit [[lm358-messverstaerker-schaltung]].\n"
            ),
        },
        follow_redirects=False,
    )
    assert resp2.status_code == 303

    # 1. Startansicht (GET /wiki without slug): slim header, compact sidebar icons, "Zuletzt bearbeitet", All Notes & User Guide
    home_resp = await wiki_client.get("/wiki")
    assert home_resp.status_code == 200
    hhtml = home_resp.text

    # Slim header: calm one-liner subtitle, SINGLE "+ Neue Notiz" button, NO big "Dateien synchronisieren" text button
    assert "Werkstatt-Notizen, Schaltungsideen und Anleitungen verknüpft mit Bauteilen &amp; Lagerorten." in hhtml
    assert 'id="wiki-new-note-btn"' in hhtml
    assert hhtml.count('href="/wiki/new"') == 1
    assert "<span>Dateien synchronisieren</span>" not in hhtml

    # Sidebar: compact sync (↻) & import (↑) icon buttons with exact titles, sidebar drag-drop, horizontal type pills
    assert 'data-testid="wiki-sidebar-sync-btn"' in hhtml
    assert 'title="Wiki-Dateien jetzt synchronisieren"' in hhtml
    assert 'data-testid="wiki-sidebar-import-btn"' in hhtml
    assert 'title=".md-Datei importieren"' in hhtml
    assert 'data-testid="wiki-md-import-dropzone"' not in hhtml
    for pill_label in ("Alle", "Schaltungsnotiz", "Reparaturprotokoll", "Anleitung", "Referenz"):
        assert pill_label in hhtml

    # Home View right panel (with notes): compact "Zuletzt bearbeitet" cards, NO embedded User Guide
    assert 'data-testid="wiki-home-recent"' in hhtml
    assert "Zuletzt bearbeitet" in hhtml
    assert 'data-recent-slug="lm358-messverstaerker-schaltung"' in hhtml
    assert "LM358 Dual Op-Amp" in hhtml
    assert 'data-testid="wiki-home-all-notes"' not in hhtml
    assert 'data-testid="wiki-home-user-guide"' not in hhtml
    assert 'data-testid="wiki-guide-toc"' not in hhtml

    # 2. Contextual Search Snippets with <mark> highlighting (Obsidian-style)
    search_resp = await wiki_client.get("/wiki?q=Restwelligkeit")
    assert search_resp.status_code == 200
    shtml = search_resp.text
    assert 'data-wiki-hit="netzteil-reparatur"' in shtml
    assert "<mark>Restwelligkeit</mark>" in shtml

    # 3. 0-Hit Search & 0-Hit Filter Fallbacks: 1-click Reset + Link to /help search
    zero_search = await wiki_client.get("/wiki?q=UnbekannterQuantenFluxKompensator99")
    assert zero_search.status_code == 200
    zhtml = zero_search.text
    assert 'data-testid="wiki-no-results"' in zhtml
    assert 'data-testid="wiki-reset-filters-btn"' in zhtml
    assert "Filter zurücksetzen" in zhtml
    assert 'data-testid="wiki-search-help-link"' in zhtml
    assert '/help?q=UnbekannterQuantenFluxKompensator99' in zhtml

    zero_filter = await wiki_client.get("/wiki?type=reference")
    assert zero_filter.status_code == 200
    zfhtml = zero_filter.text
    assert 'data-testid="wiki-no-filter-results"' in zfhtml
    assert 'data-testid="wiki-reset-filters-btn"' in zfhtml

    # 4. Opened Wiki Page (780px Reader + Split/Edit Toggle + Callouts + Syntax Code Copy + Interactive Checklists + Entity Cards + Backlinks + ⋯ Menu)
    reader_resp = await wiki_client.get("/wiki/lm358-messverstaerker-schaltung")
    assert reader_resp.status_code == 200
    rhtml = reader_resp.text

    assert 'data-testid="wiki-reader-column"' in rhtml
    assert 'data-testid="wiki-reader-tags"' in rhtml
    assert "#opamp" in rhtml
    assert 'data-callout="warning"' in rhtml
    assert "Versorgungsspannung pruefen" in rhtml
    assert 'data-testid="wiki-copy-code-btn"' in rhtml
    assert 'class="wiki-tok-kw"' in rhtml
    assert 'class="wiki-task-checkbox"' in rhtml
    assert 'data-task-index="1"' in rhtml
    assert 'data-testid="wiki-entity-cards"' in rhtml
    assert f'data-pbl-location-id="{loc_id}"' in rhtml
    assert 'data-testid="wiki-backlinks-section"' in rhtml
    assert 'data-backlink-slug="netzteil-reparatur"' in rhtml
    assert 'data-testid="wiki-reader-mode-toggle"' in rhtml
    assert 'data-testid="wiki-actions-menu-btn"' in rhtml
    assert 'data-testid="wiki-actions-menu"' in rhtml
    assert 'id="wiki-export-md-btn"' in rhtml
    assert 'id="wiki-edit-page-btn"' in rhtml

    # 5. Interactive Checklist Toggle persists directly to ./data/wiki/<slug>.md
    toggle_resp = await wiki_client.post(
        "/wiki/lm358-messverstaerker-schaltung/toggle-task",
        json={"task_index": 1, "checked": True},
    )
    assert toggle_resp.status_code == 200
    assert toggle_resp.json()["checked"] is True

    md_disk = (settings.wiki_dir / "lm358-messverstaerker-schaltung.md").read_text(encoding="utf-8")
    assert "- [x] Frequenzgang bis 20 kHz pruefen" in md_disk


@pytest.mark.asyncio
async def test_wiki_live_preview_live_typing_edge_cases_and_entity_cards(wiki_client: AsyncClient) -> None:
    """
    Live preview endpoint and editor templates must handle incomplete live-typed Markdown
    (bare `#`, `## `, `- `, `- [ ] `, `1. `, `#hashtag`) without stalling and render all
    Markdown blocks plus clickable BEAKER entity chips and cards.
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        user = (await session.execute(select(User).limit(1))).scalars().first()
        assert user is not None
        loc = StorageLocation(name="Shelf C3", code="LOC-C3", description="Oscillator drawer")
        session.add(loc)
        await session.flush()

        item = Item(
            name="CD40106 Schmitt Trigger",
            code="IC-40106",
            unit="pcs",
            min_stock=2,
            attributes={"mpn": "CD40106BE"},
        )
        session.add(item)
        await session.flush()
        session.add(ItemStock(item_id=item.id, storage_location_id=loc.id, quantity=18))

        project = Project(
            name="Hex Oscillator Synth",
            description="6-voice drone generator",
            owner_user_id=user.id,
        )
        session.add(project)
        await session.commit()

        await WikiIndexService.save_page(
            session,
            title="Power Rail Decoupling",
            slug="power-rail-decoupling",
            page_type="circuit_note",
            body="Use 100nF ceramic bypass caps close to `VDD`.\n",
            tags="power, decoupling",
        )
        item_id = int(item.id)
        loc_id = int(loc.id)
        proj_id = int(project.id)

    # 1. Verify /wiki/new and /wiki/{slug}/edit bind wikiEditor() and @keydown/@input helpers
    new_resp = await wiki_client.get("/wiki/new")
    assert new_resp.status_code == 200
    assert 'x-data="wikiEditor()"' in new_resp.text
    assert '@keydown="onTextareaKeydown($event)"' in new_resp.text
    assert '@input="onTextareaInput($event)"' in new_resp.text
    assert "@click=\"setViewMode('split')\"" in new_resp.text
    assert "@click=\"setViewMode('editor')\"" in new_resp.text
    assert "@click=\"setViewMode('preview')\"" in new_resp.text
    assert '@click="insertCodeBlock()"' in new_resp.text

    edit_resp = await wiki_client.get("/wiki/power-rail-decoupling/edit")
    assert edit_resp.status_code == 200
    assert 'x-data="wikiEditor()"' in edit_resp.text
    assert '<code class="mono">VDD</code>' in edit_resp.text

    reader_resp = await wiki_client.get("/wiki/power-rail-decoupling")
    assert reader_resp.status_code == 200
    assert "x-data=\"wikiReader(" in reader_resp.text
    assert '@keydown="onInlineKeydown($event)"' in reader_resp.text

    # 2. Live-typing partial tokens that previously stalled _render_markdown_blocks
    for partial_md in (
        "#",
        "## ",
        "### ",
        "####### seven hashes",
        "#hashtag_without_space",
        "# Live Title\n\n- Point A\n## ",
        "- ",
        "- [ ] ",
        "1. ",
        "```\nunclosed_code()",
        "[[]]",
    ):
        resp = await wiki_client.post("/wiki/preview", data={"body": partial_md})
        assert resp.status_code == 200

    # 3. Full Markdown + BEAKER entity cards live preview
    rich_markdown = (
        "# Main Spec\n"
        "## Sub Heading\n"
        "### Pinout Details\n\n"
        "- Supply `VCC` at +9V\n"
        "1. Connect ground\n"
        "- [ ] Measure frequency\n\n"
        "```c\n"
        "const int freq_hz = 440;\n"
        "```\n\n"
        "| Pin | Signal |\n"
        "| --- | --- |\n"
        "| 14 | VDD |\n\n"
        f"Refs: [[item:{item_id}]] [[project:{proj_id}]] [[loc:{loc_id}]] [[power-rail-decoupling]]\n"
    )
    prev_resp = await wiki_client.post("/wiki/preview", data={"body": rich_markdown})
    assert prev_resp.status_code == 200
    phtml = prev_resp.text

    assert '<h1 id="main-spec">Main Spec</h1>' in phtml
    assert '<h2 id="sub-heading">Sub Heading</h2>' in phtml
    assert '<h3 id="pinout-details">Pinout Details</h3>' in phtml
    assert '<code class="mono">VCC</code>' in phtml
    assert "<ul><li>Supply" in phtml
    assert "<ol><li>Connect ground</li></ol>" in phtml
    assert 'class="wiki-checklist"' in phtml
    assert 'class="wiki-code-block"' in phtml
    assert "freq_hz" in phtml
    assert 'class="wiki-table"' in phtml
    assert "<th>Pin</th><th>Signal</th>" in phtml

    # Clickable inline chips + entity cards + human title on [[slug]]
    assert f'@click.prevent="openItemDrawer({item_id})"' in phtml
    assert f'data-entity-card="item" data-item-id="{item_id}"' in phtml
    assert "CD40106 Schmitt Trigger" in phtml
    assert f'data-entity-card="project" data-project-id="{proj_id}"' in phtml
    assert "Hex Oscillator Synth" in phtml
    assert f'data-entity-card="location" data-location-id="{loc_id}"' in phtml
    assert "Shelf C3" in phtml
    assert 'data-wiki-slug="power-rail-decoupling">Power Rail Decoupling</a>' in phtml


def test_wiki_markdown_keydown_autocomplete_helper() -> None:
    """Verify Vanilla/Alpine Markdown @keydown autocomplete helper behavior in beaker.js."""
    import shutil
    import subprocess

    beaker_js = (Path(__file__).resolve().parents[1] / "app" / "static" / "js" / "beaker.js").read_text(
        encoding="utf-8"
    )
    assert "window.handleBeakerMarkdownKeydown" in beaker_js
    assert 'Alpine.data("wikiEditor"' in beaker_js
    assert 'Alpine.data("wikiReader"' in beaker_js

    osascript_bin = shutil.which("osascript")
    node_bin = shutil.which("node")
    if not osascript_bin and not node_bin:
        pytest.skip("No local JS runtime (osascript/node) available")

    js_test = f"""
    const window = {{ addEventListener() {{}}, matchMedia() {{ return {{ matches: false, addEventListener() {{}} }}; }} }};
    const document = {{
      addEventListener(ev, fn) {{ if (ev === "alpine:init") this._alpineInit = fn; }},
      querySelectorAll() {{ return []; }},
      querySelector() {{ return null; }},
      getElementById() {{ return null; }},
      body: {{ addEventListener() {{}}, getAttribute() {{ return "false"; }} }},
      documentElement: {{ getAttribute() {{ return "light"; }}, setAttribute() {{}}, removeAttribute() {{}} }}
    }};
    const Alpine = {{ data(name, factory) {{ window["__data_" + name] = factory; }} }};
    {beaker_js}
    document._alpineInit();

    function makeTa(value, pos, endPos) {{
      const listeners = {{}};
      return {{
        value,
        selectionStart: pos,
        selectionEnd: endPos === undefined ? pos : endPos,
        addEventListener(type, fn) {{ (listeners[type] = listeners[type] || []).push(fn); }},
        setRangeText(rep, s, e, mode) {{
          this.value = this.value.slice(0, s) + rep + this.value.slice(e);
          if (mode === "end") this.selectionStart = this.selectionEnd = s + rep.length;
        }},
        setSelectionRange(s, e) {{ this.selectionStart = s; this.selectionEnd = e; }}
      }};
    }}

    function press(ta, key, opts = {{}}) {{
      let prevented = false;
      const ev = Object.assign({{
        key, shiftKey: false, ctrlKey: false, metaKey: false, altKey: false, isComposing: false,
        preventDefault() {{ prevented = true; }}
      }}, opts);
      window.handleBeakerMarkdownKeydown(ev, ta, () => {{}});
      return {{ prevented, value: ta.value, pos: ta.selectionStart }};
    }}

    function check(cond, msg) {{ if (!cond) throw new Error(msg); }}

    // Unordered list continuation + Smart Exit
    let ta = makeTa("  - Cap 100nF", 13);
    let r = press(ta, "Enter");
    check(r.prevented && r.value === "  - Cap 100nF\\n  - " && r.pos === 18, "ul continue");
    r = press(ta, "Enter");
    check(r.prevented && r.value === "  - Cap 100nF\\n" && r.pos === 14, "ul smart exit");

    // Task checklist continuation + Smart Exit
    ta = makeTa("- [x] Solder IC", 15);
    r = press(ta, "Enter");
    check(r.prevented && r.value === "- [x] Solder IC\\n- [ ] " && r.pos === 22, "task continue");
    r = press(ta, "Enter");
    check(r.prevented && r.value === "- [x] Solder IC\\n" && r.pos === 16, "task smart exit");

    // Ordered list auto-increment (1. -> 2. -> 3.) + Smart Exit
    ta = makeTa("1. First", 8);
    r = press(ta, "Enter");
    check(r.prevented && r.value === "1. First\\n2. " && r.pos === 12, "ol 1->2");
    ta.setRangeText("Second", ta.selectionStart, ta.selectionEnd, "end");
    r = press(ta, "Enter");
    check(r.prevented && r.value === "1. First\\n2. Second\\n3. " && r.pos === 22, "ol 2->3");
    r = press(ta, "Enter");
    check(r.prevented && r.value === "1. First\\n2. Second\\n" && r.pos === 19, "ol smart exit");

    // Blockquote continuation + Smart Exit
    ta = makeTa("> Note A", 8);
    r = press(ta, "Enter");
    check(r.prevented && r.value === "> Note A\\n> " && r.pos === 11, "bq continue");
    r = press(ta, "Enter");
    check(r.prevented && r.value === "> Note A\\n" && r.pos === 9, "bq smart exit");

    // Code fence 3rd backtick auto-pairing
    ta = makeTa("``", 2);
    r = press(ta, "`");
    check(r.prevented && r.value === "```\\n\\n```" && r.pos === 4, "fence auto-pair");

    // Wikilink [[ auto-pairing & closing ]] overtype
    ta = makeTa("[", 1);
    r = press(ta, "[", {{ altKey: true }});
    check(r.prevented && r.value === "[[]]" && r.pos === 2, "wikilink auto-pair");
    ta.setRangeText("item:1", 2, 2, "end");
    r = press(ta, "]");
    check(r.prevented && r.value === "[[item:1]]" && r.pos === 9, "wikilink overtype 1");
    r = press(ta, "]");
    check(r.prevented && r.value === "[[item:1]]" && r.pos === 10, "wikilink overtype 2");

    // Tab / Shift+Tab 2-space indent & outdent
    ta = makeTa("- Subitem", 9);
    r = press(ta, "Tab");
    check(r.prevented && r.value === "  - Subitem" && r.pos === 11, "tab indent");
    r = press(ta, "Tab", {{ shiftKey: true }});
    check(r.prevented && r.value === "- Subitem" && r.pos === 9, "shift-tab outdent");
    """

    cmd = [osascript_bin, "-l", "JavaScript", "-e", js_test] if osascript_bin else [node_bin, "-e", js_test]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"JS test failed: {proc.stdout}\n{proc.stderr}"


@pytest.mark.asyncio
async def test_plugin_dev_guides_served_and_indexed(wiki_client: AsyncClient) -> None:
    """
    Both EN and DE Custom Plugins, Tools & Widgets developer guides must be served
    under /help/{slug} (with legacy redirect from /wiki/guide/{slug}), linked in /help,
    and indexed in FTS5 without cluttering /wiki.
    """
    help_home = await wiki_client.get("/help")
    assert help_home.status_code == 200
    assert "/help/plugin_dev_de" in help_home.text
    assert 'data-testid="help-guide-toc"' in help_home.text

    legacy_redir = await wiki_client.get("/wiki/guide/plugin_dev_de", follow_redirects=False)
    assert legacy_redir.status_code == 302
    assert legacy_redir.headers["location"] == "/help/plugin_dev_de"

    de_resp = await wiki_client.get("/help/plugin_dev_de")
    assert de_resp.status_code == 200
    assert "Entwicklerhandbuch: Custom Plugins, Tools &amp; Widgets" in de_resp.text
    assert "manifest.yaml" in de_resp.text
    assert "tool.yaml" in de_resp.text
    assert "widget.yaml" in de_resp.text

    en_resp = await wiki_client.get("/help/plugin_dev_en")
    assert en_resp.status_code == 200
    assert "Custom Plugins, Tools &amp; Widgets Developer Guide" in en_resp.text
    assert "http_json" in en_resp.text
    assert "provider.py" in en_resp.text
    toc_start = en_resp.text.index('data-testid="help-guide-toc"')
    toc_end = en_resp.text.index("</nav>", toc_start)
    toc_html = en_resp.text[toc_start:toc_end]
    assert "1. Custom Domain Plugins" in toc_html
    assert "Workflow Dashboard" not in toc_html

    search_resp = await wiki_client.get("/help?q=http_json")
    assert search_resp.status_code == 200
    assert "/help/plugin_dev_" in search_resp.text


@pytest.mark.asyncio
async def test_help_and_ask_beaker_decoupled_from_wiki_rbac(
    wiki_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    App documentation (/help & get_beaker_help) must be accessible without wiki:read,
    while Ask Beaker's search_knowledge still enforces wiki:read & visibility RBAC on Wiki notes.
    """
    from app.models import Role, User
    from app.services.assistant_service import AssistantService
    from app.services.auth_service import CurrentUserContext
    from app.services.wiki_service import WikiIndexService

    monkeypatch.setattr(get_settings(), "auth_mode", "local")
    session_factory = get_session_factory()
    async with session_factory() as session:
        admin_user = (await session.execute(select(User).order_by(User.id.asc()))).scalars().first()
        assert admin_user is not None and admin_user.id is not None
        await WikiIndexService.save_page(
            session,
            title="Secret Lab Calibration",
            slug="secret-lab-calibration",
            page_type="general",
            visibility="private",
            owner_user_id=admin_user.id,
            body="Secret calibration procedure for bench DMM.",
        )
        no_wiki_role = Role(
            name="no_wiki_viewer",
            permissions=["item:read", "assistant:use"],
            allowed_plugins=["electronics"],
        )
        session.add(no_wiki_role)
        await session.flush()
        limited_user = User(
            username="limited_help_user",
            display_name="Limited Help User",
            role_id=no_wiki_role.id,
            is_active=True,
        )
        session.add(limited_user)
        await session.commit()
        await session.refresh(limited_user)

        limited_ctx = CurrentUserContext(user=limited_user, role=no_wiki_role)
        cites: list = []
        help_res = await AssistantService.execute_tool(
            session,
            limited_ctx,
            "get_beaker_help",
            {"topic": "inventory"},
            locale="en",
            citations_sink=cites,
        )
        assert help_res["ok"] is True
        assert any(c.url.startswith("/help/") for c in cites)

        wiki_res = await AssistantService.execute_tool(
            session,
            limited_ctx,
            "search_knowledge",
            {"query": "Secret calibration", "source_type": "wiki"},
            locale="en",
            citations_sink=[],
        )
        assert wiki_res["ok"] is True
        assert wiki_res["count"] == 0

