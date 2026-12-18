from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BEAKER_JS = ROOT / "app" / "static" / "js" / "beaker.js"
PCB_JS = ROOT / "app" / "static" / "js" / "pcb_inspector.js"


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
