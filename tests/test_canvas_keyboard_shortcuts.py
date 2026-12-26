from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AuthService, InventoryService

ROOT = Path(__file__).resolve().parent.parent
BEAKER_JS = ROOT / "app" / "static" / "js" / "beaker.js"
PCB_JS = ROOT / "app" / "static" / "js" / "pcb_inspector.js"
EN_JSON = ROOT / "app" / "locales" / "en.json"
DE_JSON = ROOT / "app" / "locales" / "de.json"
STUDIO_CANVAS_HTML = ROOT / "app" / "templates" / "partials" / "_studio_canvas.html"
CABINET_STAGE_HTML = ROOT / "app" / "templates" / "partials" / "visual_cabinet_stage.html"


def test_focus_guard_checks_active_element_and_editable_tags() -> None:
    beaker_src = BEAKER_JS.read_text(encoding="utf-8")
    pcb_src = PCB_JS.read_text(encoding="utf-8")

    for token in (
        "beakerIsTypingElement",
        "beakerIsTypingFocused",
        "document.activeElement",
        '"input"',
        '"textarea"',
        '"select"',
        "isContentEditable",
    ):
        assert token in beaker_src

    assert "isTypingFocused" in pcb_src
    assert "document.activeElement" in pcb_src
    assert "beakerIsTypingFocused(event)" in beaker_src
    assert "beakerIsTypingFocused(evt)" in beaker_src


def test_capture_review_keyboard_shortcuts_and_single_box_delete_guard() -> None:
    beaker_src = BEAKER_JS.read_text(encoding="utf-8")
    start = beaker_src.index("onInspectorKeydown(event)")
    end = beaker_src.index("onFootprintInput(idx, val)")
    block = beaker_src[start:end]

    # Esc cascade: drawBoxMode -> modals/dialogs -> blur/loupe -> deselect active box
    assert "this.drawBoxMode = false" in block
    assert "this.aiNoteOpen = false" in block
    assert "this.$refs.fpDialog.close()" in block
    assert "this.$refs.reanalyzeConfirmDialog.close()" in block
    assert 'this.stageViewMode === "loupe"' in block
    assert "this.selectFullImageOverview()" in block

    # Delete/Backspace deletes active box (multi-box or single-box) & supports 1-step undo
    assert '"Delete"' in block and '"Backspace"' in block
    assert "this.deleteActiveBox()" in block
    assert "this.undoDeleteActiveBox()" in block


def test_pcb_inspector_keyboard_shortcuts_and_delete_undo() -> None:
    pcb_src = PCB_JS.read_text(encoding="utf-8")
    start = pcb_src.index("onWindowKeydown(evt)")
    end = pcb_src.index("onWindowKeyup(evt)")
    block = pcb_src[start:end]

    # Esc cascade: draw/trace/pin -> dialog -> loupe -> deselect active box
    assert "this.drawBoxMode = false" in block
    assert "this.cancelTraceDraw()" in block
    assert "this.pinSilkscreenMode = false" in block
    assert "this.closeFootprintCatalog()" in block
    assert 'this.stageViewMode === "loupe"' in block
    assert "this.selectFullBoardOverview()" in block

    # Delete/Backspace & 1-step undo
    assert '"Delete"' in block and '"Backspace"' in block
    assert "this.deleteBox(this.selectedCompIdx)" in block
    assert "this.undoDeleteBox()" in block


def test_visual_cabinet_keyboard_shortcuts_and_esc_cascade() -> None:
    beaker_src = BEAKER_JS.read_text(encoding="utf-8")
    start = beaker_src.index("onFullscreenKeydown(evt)")
    end = beaker_src.index("onFullscreenKeyup(evt)")
    block = beaker_src[start:end]

    # Esc cascade: grid popover -> draw/grid tool -> pending assign -> deselect box -> exit
    assert "this.cancelRegionGridPopover()" in block
    assert 'this.tool === "draw" || this.tool === "grid"' in block
    assert 'this.setTool("select")' in block
    assert 'this.selectedBoxUid = ""' in block

    # Delete/Backspace removes only visual box & supports 1-step undo
    assert "this.deleteSelectedBox()" in block
    assert "this.undoDeleteCabinetBox()" in block


def test_extended_canvas_shortcuts_undo_and_cheatsheet_modal() -> None:
    beaker_src = BEAKER_JS.read_text(encoding="utf-8")
    pcb_src = PCB_JS.read_text(encoding="utf-8")
    studio_html = STUDIO_CANVAS_HTML.read_text(encoding="utf-8")
    cabinet_html = CABINET_STAGE_HTML.read_text(encoding="utf-8")
    en_dict = json.loads(EN_JSON.read_text(encoding="utf-8"))
    de_dict = json.loads(DE_JSON.read_text(encoding="utf-8"))

    # I18n keys for shortcuts + undo toast
    assert "shortcuts" in en_dict and "shortcuts" in de_dict
    assert en_dict["shortcuts"]["action_undone"] == "Action undone"
    assert de_dict["shortcuts"]["action_undone"] == "Aktion rückgängig gemacht"
    assert set(en_dict["shortcuts"].keys()) == set(de_dict["shortcuts"].keys())

    # Shared toast + contextual ? cheatsheet modal
    assert "window.showBeakerToast" in beaker_src
    assert "window.BeakerShortcuts" in beaker_src
    assert "shortcut-cheatsheet-modal" in beaker_src

    # Toolbar trigger buttons in all 3 templates
    assert 'data-testid="review-shortcuts-btn"' in studio_html
    assert 'data-testid="pcb-shortcuts-btn"' in studio_html
    assert 'data-testid="cabinet-shortcuts-btn"' in cabinet_html

    # Component Review shortcuts + 1-step undo
    rev_block = beaker_src[beaker_src.index("onInspectorKeydown(event)") : beaker_src.index("onFootprintInput(idx, val)")]
    for tok in (
        'window.BeakerShortcuts.toggle("review")',
        "this.stepMacroBox(-1)",
        "this.stepMacroBox(1)",
        "this.stepStageZoom(1)",
        "this.stepStageZoom(-1)",
        "this.splitActiveBox()",
        "this.analyzeActiveCrop(this.currentIndex)",
        "this.toggleCurrentItemIgnore()",
        "this.applyOcrToken(this.currentIndex",
        "this.submitReviewForm()",
    ):
        assert tok in rev_block
    assert "pushBoxUndoSnapshot()" in beaker_src

    # PCB Inspector shortcuts + 1-step undo
    pcb_block = pcb_src[pcb_src.index("onWindowKeydown(evt)") : pcb_src.index("onWindowKeyup(evt)")]
    for tok in (
        'window.BeakerShortcuts.toggle("pcb")',
        "this.saveAnalysis()",
        "this.toggleDrawBoxMode()",
        "this.cycleOverlayLayers()",
        "this.startTraceDraw()",
        "this.addComponentToInventory(this.selectedCompIdx)",
        "this.analyzeZoomRegion()",
        "this.analyzeBoard()",
    ):
        assert tok in pcb_block
    assert "pushBoxUndoSnapshot()" in pcb_src

    # Cabinet Editor shortcuts + 1-step undo
    cab_block = beaker_src[beaker_src.index("onFullscreenKeydown(evt)") : beaker_src.index("onFullscreenKeyup(evt)")]
    for tok in (
        'window.BeakerShortcuts.toggle("cabinet")',
        "this.stepActiveCabinetBox(-1)",
        "this.stepActiveCabinetBox(1)",
        "this.saveBatch()",
        "this.duplicateSelectedBox()",
        "this.showStatusOverlay = !this.showStatusOverlay",
        "this.triggerLedTestById(this.activeBox.childId)",
        "this.printActiveChildLabel()",
        "this.openCompartment({ id: this.activeBox.childId })",
    ):
        assert tok in cab_block
    assert "pushCabinetUndoSnapshot()" in beaker_src


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_shortcuts_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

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

    await dispose_engine()
    get_settings.cache_clear()


async def test_all_three_canvas_templates_render_with_shortcut_triggers(client: AsyncClient) -> None:
    # 1. Component Review (/items/capture)
    cap_resp = await client.get("/items/capture")
    assert cap_resp.status_code == 200

    # 2. PCB Inspector (/tools/pcb-inspector)
    pcb_resp = await client.get("/tools/pcb-inspector")
    assert pcb_resp.status_code == 200
    assert 'data-testid="pcb-shortcuts-btn"' in pcb_resp.text

    # 3. Locations / Cabinet Editor (/locations)
    loc_resp = await client.get("/locations")
    assert loc_resp.status_code == 200


def test_shortcut_cheatsheet_modal_overlay_styling_and_cache_busting() -> None:
    beaker_src = BEAKER_JS.read_text(encoding="utf-8")
    css_src = (ROOT / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    base_html = (ROOT / "app" / "templates" / "base.html").read_text(encoding="utf-8")

    # Asset versions bumped in base.html so cached browsers load modal CSS + JS
    import re

    css_v = re.search(r"/static/css/beaker\.css\?v=(\d+)", base_html)
    js_v = re.search(r"/static/js/beaker\.js\?v=(\d+)", base_html)
    pcb_v = re.search(r"/static/js/pcb_inspector\.js\?v=(\d+)", base_html)
    assert css_v is not None and int(css_v.group(1)) >= 80
    assert js_v is not None and int(js_v.group(1)) >= 72
    assert pcb_v is not None and int(pcb_v.group(1)) >= 8

    # Modal uses flex rows (no raw <ul>/<li> bullets), key separators, and Esc badge
    assert '<div class="beaker-shortcut-list">' in beaker_src
    assert '<div class="beaker-shortcut-row">' in beaker_src
    assert '<ul class="beaker-shortcut-list">' not in beaker_src
    assert "beaker-kbd-sep" in beaker_src
    assert "beaker-shortcut-esc-badge" in beaker_src
    assert "_bindEscHandler" in beaker_src

    # CSS defines fixed full-viewport overlay backdrop and theme-aware card/row/kbd styles
    css_block = css_src[css_src.index(".beaker-shortcut-backdrop") :]
    assert "position: fixed;" in css_block
    assert "inset: 0;" in css_block
    assert "background: var(--bg-surface);" in css_block
    assert ".beaker-shortcut-row:last-child" in css_block
    assert ".beaker-kbd-sep" in css_block
    assert ".beaker-kbd" in css_block
