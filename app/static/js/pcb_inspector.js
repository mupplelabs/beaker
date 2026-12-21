/* =========================================================================
   BEAKER PCB Inspector Studio (`mode: "pcb_inspector"`)
   Built on shared `window.BeakerStudioCanvas` + `_studio_canvas.html`:
   - Shared Overview / Marking Loupe, 8-Handle Bounding Boxes, Spotlight & Crosshair
   - Live Vision-LLM Progress Overlay, Elapsed Timer & AbortController Cancel
   - Zoom-Region Re-Analysis (zoom > 115%) with IoU > 0.45 Deduplication
   - Capture-Style Inspector Detail Card (Mini-Crop, OCR Token Pills, KiCad Footprint)
   - PCB Diagnostic Measurements, Silkscreen Jump-Marks, Trace Overlays & BOM/Stock
   ========================================================================= */
(function () {
  "use strict";

  var TRACE_PALETTE = [
    { name: "Cyan", hex: "#22d3ee" },
    { name: "Emerald", hex: "#10b981" },
    { name: "Amber", hex: "#f59e0b" },
    { name: "Magenta", hex: "#ec4899" },
    { name: "Red", hex: "#ef4444" },
  ];

  var PILL_GROUPS = ["all", "parts", "testpoints", "silk"];

  function clamp(val, min, max) {
    return Math.min(max, Math.max(min, val));
  }

  function createPcbInspectorWorkspace() {
    var studioApi =
      (typeof window !== "undefined" && window.BeakerStudioCanvas) || null;
    var loupeMixin =
      studioApi && typeof studioApi.createStudioLoupeMixin === "function"
        ? studioApi.createStudioLoupeMixin({ mode: "pcb_inspector" })
        : {};

    var baseObj = {
      // User & persistence context
      userId: 1,
      analysisId: null,
      boardTitle: "",
      boardRevision: "",
      boardSummary: "",
      analysisSource: "vision_llm",
      projectId: "",
      itemId: null,
      imagePath: "",
      stagedDataUrl: "",
      stagedBlobUrl: "",
      selectedFile: null,
      selectedFileName: "",
      boardQuery: "",
      boardHintOpen: false,
      dropHover: false,
      i18n: {},

      // Permissions & reference lists
      canEdit: true,
      canSave: true,
      canCreateItem: true,
      canTriggerHardware: false,
      savedAnalyses: [],
      editableProjects: [],
      storageLocations: [],
      targetBomProjectId: "",
      targetInventoryLocId: "",

      // Core inspection datasets
      components: [],
      silkscreenMarkers: [],
      traceOverlays: [],
      notesMd: "",

      // Selection & right-panel state
      rightTab: "components",
      componentFilter: "",
      selectedCompIdx: 0,
      selectedSilkIdx: null,
      fullImageSelected: false,
      savedListOpen: false,
      studioSavedOpen: false,
      pillGroupMode: "all",

      // Shared Studio Canvas & Loupe state
      boardNaturalW: 960,
      boardNaturalH: 640,
      rotationDeg: 0,
      spacePressed: false,
      drawBoxMode: false,
      pendingRestoredViewport: null,

      // OCR Token Pills & Offline KiCad/Custom Footprint Picker State
      ocrApplyTarget: "mpn",
      ocrMaxVisiblePills: 4,
      ocrPillsExpanded: false,
      mobileFootprintExpanded: false,
      footprintCache: {},
      fpQuery: "",
      fpGroup: "all",
      fpResults: [],
      fpLoading: false,

      // Overlay layer switches
      showComponents: true,
      showSilkscreen: true,
      showTraces: true,
      _boxUndoSnapshot: null,

      // Manual Trace / Net & Silkscreen Pin tools
      tracePalette: TRACE_PALETTE,
      drawTraceMode: false,
      draftTrace: {
        net_label: "NET_1",
        color: "#22d3ee",
        notes: "",
        nextPinLabel: "",
        points: [],
      },
      pinSilkscreenMode: false,
      newSilkLabel: "TP1",
      newSilkKind: "test_point",

      // Webcam state
      webcamOpen: false,
      webcamStream: null,

      // Async status, live elapsed timer, AbortController, ROI scan & Auto-Save feedback
      isAnalyzing: false,
      analysisMode: "board",
      elapsedSeconds: 0,
      analysisTimer: null,
      analysisAbortController: null,
      analyzing: false,
      analyzingRegion: false,
      saving: false,
      autoSaveState: "saved",
      autoSaveDirty: false,
      autoSaveTimer: null,
      viewportSyncTimer: null,
      hydrating: false,
      actionBusy: false,
      toastKind: "success",
      toastTimer: null,
      statusMsg: "",
      errorMsg: "",
      pblFeedback: {},
      dsFeedback: {},
      dsLinks: {},
      dsBusy: {},

      init() {
        var bootEl = document.getElementById("pcb-inspector-bootstrap");
        var boot = null;
        if (bootEl && bootEl.textContent) {
          try {
            boot = JSON.parse(bootEl.textContent);
          } catch (_err) {
            boot = null;
          }
        }

        if (boot) {
          this.userId = Number(boot.user_id) || 1;
          this.canEdit = Boolean(boot.can_edit_analysis);
          this.canSave = Boolean(boot.can_save_analysis);
          this.canCreateItem = Boolean(boot.can_create_item);
          this.canTriggerHardware = Boolean(boot.can_trigger_hardware);
          this.savedAnalyses = Array.isArray(boot.saved_analyses) ? boot.saved_analyses : [];
          this.editableProjects = Array.isArray(boot.editable_projects) ? boot.editable_projects : [];
          this.storageLocations = Array.isArray(boot.storage_locations) ? boot.storage_locations : [];
          if (boot.i18n && typeof boot.i18n === "object") {
            this.i18n = boot.i18n;
          }

          if (boot.prefill_project_id) {
            this.projectId = String(boot.prefill_project_id);
            this.targetBomProjectId = String(boot.prefill_project_id);
          } else if (this.editableProjects.length > 0) {
            this.targetBomProjectId = String(this.editableProjects[0].id);
          }

          if (boot.initial_analysis) {
            this.applyAnalysisPayload(boot.initial_analysis, boot.initial_viewport_state || null);
          } else if (boot.prefill_item) {
            this.itemId = boot.prefill_item.id || null;
            this.boardQuery = boot.prefill_item.name || "";
            this.boardHintOpen = Boolean(this.boardQuery);
            if (boot.prefill_item.image_path) {
              this.imagePath = boot.prefill_item.image_path;
              this.analyzeBoard();
            }
          } else if (boot.prefill_preset) {
            this.boardQuery = boot.prefill_preset;
            this.analyzeBoard();
          } else {
            this.tryRestoreLocalDraftFallback();
          }
        }

        this.$nextTick(() => {
          if (this.pendingRestoredViewport) {
            this.applyViewportSnapshot(this.pendingRestoredViewport);
            this.pendingRestoredViewport = null;
          }
          this.renderMiniCrop();
          this.ensureActiveFootprintResolved();
        });

        this.$watch("selectedCompIdx", () => {
          this.ocrPillsExpanded = false;
          this.$nextTick(() => {
            this.renderMiniCrop();
            if (this.stageViewMode === "loupe") this.renderLoupeCanvas();
            this.ensureActiveFootprintResolved();
            this.scrollSelectedPillIntoView();
          });
          this.scheduleViewportSync();
        });

        var self = this;
        window.addEventListener("pagehide", function () {
          self.flushPendingPersistence();
        });
        document.addEventListener("visibilitychange", function () {
          if (document.visibilityState === "hidden") {
            self.flushPendingPersistence();
          }
        });
      },

      // ------------------------------------------------------------------
      // Computed Getters & i18n Helpers
      // ------------------------------------------------------------------
      t(key, fallback) {
        if (this.i18n && typeof this.i18n[key] === "string" && this.i18n[key]) {
          return this.i18n[key];
        }
        return fallback || key;
      },

      get analysisStepLabel() {
        return this.analysisMode === "region"
          ? this.t("analyzing_region_step", "Analyzing zoom region…")
          : this.t("analyzing_board_step", "Analyzing PCB…");
      },

      get formattedElapsedTimer() {
        var total = Math.max(0, Math.floor(Number(this.elapsedSeconds) || 0));
        var mm = String(Math.floor(total / 60)).padStart(2, "0");
        var ss = String(total % 60).padStart(2, "0");
        return mm + ":" + ss;
      },

      get headerStatusLabel() {
        if (this.isAnalyzing) {
          return this.t("status_analyzing", "Analyzing…");
        }
        if (this.autoSaveState === "saving" || this.saving) {
          return this.t("autosave_saving", "Saving…");
        }
        return this.t("autosave_saved", "Draft saved");
      },

      get hasActiveBoard() {
        return Boolean(
          this.isAnalyzing ||
            this.imagePath ||
            this.stagedDataUrl ||
            this.stagedBlobUrl ||
            this.components.length > 0 ||
            this.silkscreenMarkers.length > 0 ||
            this.boardTitle
        );
      },

      get displayImageUrl() {
        return this.stagedDataUrl || this.stagedBlobUrl || this.imagePath || "";
      },

      get items() {
        return this.components;
      },

      get isInitialAnalyzing() {
        return Boolean(this.isAnalyzing && this.components.length === 0);
      },

      get currentIndex() {
        if (this.selectedCompIdx === null || this.selectedCompIdx < 0) return -1;
        return this.selectedCompIdx;
      },

      get displayZoomPercent() {
        return Math.max(10, Math.min(800, Math.round(this.stageZoomScaleVal() * 100)));
      },

      get isZoomedIn() {
        return this.displayZoomPercent > 115;
      },

      get inStockCount() {
        return this.components.filter(function (c) {
          return Boolean(c && c.in_stock);
        }).length;
      },

      get filteredComponents() {
        var q = (this.componentFilter || "").trim().toLowerCase();
        var list = [];
        for (var i = 0; i < this.components.length; i++) {
          var c = this.components[i];
          if (!q) {
            list.push({ comp: c, idx: i });
            continue;
          }
          var hay = [
            c.designator,
            c.part_name,
            c.mpn,
            c.package,
            c.value,
            c.role,
            c.ocr_text,
            c.measured_voltage,
            c.measured_resistance,
            c.signal_note,
            c.status,
            c.notes,
          ]
            .filter(Boolean)
            .join(" ")
            .toLowerCase();
          if (hay.indexOf(q) !== -1) {
            list.push({ comp: c, idx: i });
          }
        }
        return list;
      },

      get activeComponent() {
        if (this.selectedCompIdx === null || this.selectedCompIdx < 0) return null;
        return this.components[this.selectedCompIdx] || null;
      },

      get activeConfidencePct() {
        var c = this.activeComponent;
        var raw = c && typeof c.confidence === "number" && !isNaN(c.confidence) ? c.confidence : 0.92;
        return Math.round(clamp(raw, 0, 1) * 100);
      },

      get activeCropDimensionsLabel() {
        var c = this.activeComponent;
        var nw = Number(this.boardNaturalW) || 0;
        var nh = Number(this.boardNaturalH) || 0;
        if (!c || !c.bbox || nw <= 0 || nh <= 0) return "";
        var wPx = Math.max(1, Math.round((c.bbox.xmax - c.bbox.xmin) * nw));
        var hPx = Math.max(1, Math.round((c.bbox.ymax - c.bbox.ymin) * nh));
        return wPx + "×" + hPx + " px";
      },

      get activeOcrTokens() {
        var c = this.activeComponent;
        if (!c || !c.ocr_text) return [];
        var api = window.BeakerStudioCanvas;
        if (api && typeof api.parseOcrTokens === "function") {
          return api.parseOcrTokens(c.ocr_text, { allowPinTokens: true, minLength: 2 });
        }
        return [
          {
            key: "raw-ocr",
            value: String(c.ocr_text).trim(),
            label: String(c.ocr_text).trim(),
            isFull: true,
          },
        ];
      },

      get visibleActiveOcrTokens() {
        var all = this.activeOcrTokens;
        if (this.ocrPillsExpanded) return all;
        return all.slice(0, this.ocrMaxVisiblePills);
      },

      get hiddenActiveOcrTokenCount() {
        return Math.max(0, this.activeOcrTokens.length - this.ocrMaxVisiblePills);
      },

      get activeFootprintEntry() {
        var c = this.activeComponent;
        var pkg = c && c.package ? String(c.package).trim() : "";
        if (!pkg) return { id: "", imageUrl: "", library: "" };
        return this.footprintCache[pkg] || { id: pkg, imageUrl: "", library: "" };
      },

      get activeFootprintImg() {
        return this.activeFootprintEntry.imageUrl || "";
      },

      get activeFootprintLib() {
        return this.activeFootprintEntry.library || "";
      },

      get pillGroupLabel() {
        if (this.pillGroupMode === "parts") return "Parts";
        if (this.pillGroupMode === "testpoints") return "TP";
        if (this.pillGroupMode === "silk") return "Silk";
        return "All";
      },

      get visibleDockPills() {
        var pills = [];
        var i;
        if (this.pillGroupMode !== "silk") {
          for (i = 0; i < this.components.length; i++) {
            var c = this.components[i];
            var isTp =
              c.box_kind === "test_point" ||
              /^TP/i.test(c.designator || "") ||
              /\bpad$/i.test(c.designator || "");
            if (this.pillGroupMode === "parts" && isTp) continue;
            if (this.pillGroupMode === "testpoints" && !isTp) continue;
            var dotKind =
              c.status === "ok"
                ? "jumper"
                : c.status === "fault"
                ? "power"
                : c.status === "warning"
                ? "test_point"
                : isTp
                ? "test_point"
                : "pin";
            pills.push({
              key: "comp-pill-" + (c.id || i),
              isSilk: false,
              idx: i,
              active: !this.fullImageSelected && this.selectedCompIdx === i && this.selectedSilkIdx === null,
              dotKind: dotKind,
              label: this.formatBoxBadge(c, i),
            });
          }
        }
        if (this.pillGroupMode === "all" || this.pillGroupMode === "silk") {
          for (i = 0; i < this.silkscreenMarkers.length; i++) {
            var mk = this.silkscreenMarkers[i];
            pills.push({
              key: "silk-pill-" + (mk.id || i),
              isSilk: true,
              idx: i,
              active: !this.fullImageSelected && this.selectedSilkIdx === i,
              dotKind: mk.kind || "label",
              label: mk.label,
            });
          }
        }
        return pills;
      },

      get activePagerCounter() {
        if (this.components.length === 0) return "0/0";
        var cur = (this.selectedCompIdx !== null && this.selectedCompIdx >= 0 ? this.selectedCompIdx : 0) + 1;
        return cur + "/" + this.components.length;
      },

      // ------------------------------------------------------------------
      // Shared Studio Canvas Parent Hooks (consumed by `bboxPhotoStage()`)
      // ------------------------------------------------------------------
      isIncluded() {
        return true;
      },

      activeBoxIndexFor() {
        return 0;
      },

      itemBoxCount() {
        return 1;
      },

      allFlatBoxes() {
        var out = [];
        for (var i = 0; i < this.components.length; i++) {
          var c = this.components[i];
          var b = (c && c.bbox) || { xmin: 0.12, ymin: 0.12, xmax: 0.28, ymax: 0.28 };
          var x = clamp(Number(b.xmin) || 0, 0, 0.985);
          var y = clamp(Number(b.ymin) || 0, 0, 0.985);
          var w = clamp((Number(b.xmax) || x + 0.1) - x, 0.015, 1 - x);
          var h = clamp((Number(b.ymax) || y + 0.1) - y, 0.015, 1 - y);
          out.push({
            id: c.id || "pcb-box-" + i,
            itemIdx: i,
            localIdx: 0,
            flatIdx: i,
            x: x,
            y: y,
            w: w,
            h: h,
            svgX: Math.round(x * 10000) / 10,
            svgY: Math.round(y * 10000) / 10,
            svgW: Math.round(w * 10000) / 10,
            svgH: Math.round(h * 10000) / 10,
            badgeLabel: this.formatBoxBadge(c, i),
            status: c.status || "untested",
            boxKind: c.box_kind || "component",
          });
        }
        return out;
      },

      currentMacroBox() {
        var comp = this.activeComponent;
        if (!comp || !comp.bbox) return null;
        return {
          idx: this.selectedCompIdx || 0,
          group: (this.selectedCompIdx || 0) + 1,
          xmin: comp.bbox.xmin,
          ymin: comp.bbox.ymin,
          xmax: comp.bbox.xmax,
          ymax: comp.bbox.ymax,
        };
      },

      selectBoxOnStage(itemIdx) {
        this.fullImageSelected = false;
        this.selectComponent(itemIdx, false);
      },

      openBoxInLoupe(itemIdx) {
        this.fullImageSelected = false;
        this.selectComponent(itemIdx, false);
        this.resetLoupeViewportState(false);
        this.setStageViewMode("loupe");
      },

      commitDrawnBox(rect) {
        if (!this.canEdit || !rect) return;
        var x0 = clamp(Number(rect.x) || 0, 0, 0.97);
        var y0 = clamp(Number(rect.y) || 0, 0, 0.97);
        var x1 = clamp(x0 + Math.max(0.02, Number(rect.w) || 0.05), x0 + 0.015, 1);
        var y1 = clamp(y0 + Math.max(0.02, Number(rect.h) || 0.05), y0 + 0.015, 1);
        this.drawBoxMode = false;
        this.createManualBox(x0, y0, x1, y1);
      },

      beginInspectorBoxTransform(itemIdx) {
        if (!this.canEdit) return;
        this.pushBoxUndoSnapshot();
        this.fullImageSelected = false;
        this.selectedCompIdx = itemIdx;
      },

      updateInspectorBoxRect(itemIdx, _localIdx, nextRect) {
        if (!this.canEdit || !nextRect || !this.components[itemIdx]) return;
        var x = clamp(Number(nextRect.x) || 0, 0, 0.985);
        var y = clamp(Number(nextRect.y) || 0, 0, 0.985);
        var w = clamp(Number(nextRect.w) || 0.02, 0.015, 1 - x);
        var h = clamp(Number(nextRect.h) || 0.02, 0.015, 1 - y);
        this.components[itemIdx].bbox = {
          xmin: Number(x.toFixed(4)),
          ymin: Number(y.toFixed(4)),
          xmax: Number((x + w).toFixed(4)),
          ymax: Number((y + h).toFixed(4)),
        };
        this.renderMiniCrop();
      },

      commitInspectorBoxTransform() {
        if (!this.canEdit) return;
        this.renderMiniCrop();
        if (this.stageViewMode === "loupe") this.renderLoupeCanvas();
        this.scheduleAutoSave();
      },

      endInspectorBoxTransform() {},

      onStageViewportChange(vp) {
        if (!vp || typeof vp !== "object") return;
        this.stageViewport = {
          zoomScale: Math.max(1, Number(vp.zoomScale) || 1),
          panRatioX: Number(vp.panRatioX) || 0,
          panRatioY: Number(vp.panRatioY) || 0,
          focusedBoxIdx: vp.focusedBoxIdx !== undefined ? vp.focusedBoxIdx : null,
          groupCursorMap: vp.groupCursorMap || {},
        };
        if (!this.hydrating) {
          this.scheduleViewportSync();
        }
      },

      setStageViewMode(mode) {
        var next = mode === "loupe" && this.activeComponent ? "loupe" : "overview";
        var enteringLoupe = next === "loupe" && this.stageViewMode !== "loupe";
        this.stageViewMode = next;
        if (next === "loupe") {
          this.drawBoxMode = false;
          this.drawTraceMode = false;
          this.pinSilkscreenMode = false;
          this.fullImageSelected = false;
          if (enteringLoupe) {
            this.resetLoupeViewportState(false);
          }
          this.$nextTick(() => this.renderLoupeCanvas());
        } else {
          this.$nextTick(() => {
            var vp = this.stageViewport;
            if (
              vp &&
              (vp.zoomScale > 1.005 ||
                Math.abs(Number(vp.panRatioX) || 0) > 0.001 ||
                Math.abs(Number(vp.panRatioY) || 0) > 0.001)
            ) {
              window.dispatchEvent(
                new CustomEvent("beaker-stage-restore-viewport", { detail: vp })
              );
            }
          });
        }
        this.scheduleViewportSync();
      },

      toggleStageViewMode() {
        if (!this.activeComponent) return;
        this.setStageViewMode(this.stageViewMode === "loupe" ? "overview" : "loupe");
      },

      rotateStage() {
        if (this.isAnalyzing) return;
        this.rotationDeg = (this.rotationDeg + 90) % 360;
        this.macroRotation = this.rotationDeg;
        if (this.stageViewMode === "loupe") {
          this.resetLoupeViewportState(false);
          this.$nextTick(() => this.renderLoupeCanvas());
        }
        this.renderMiniCrop();
        this.scheduleViewportSync();
      },

      toggleContrast() {
        if (this.isAnalyzing) return;
        this.macroHighContrast = !this.macroHighContrast;
        this.scheduleViewportSync();
      },

      selectFullBoardOverview() {
        if (this.isAnalyzing) return;
        this.fullImageSelected = true;
        this.selectedSilkIdx = null;
        this.drawBoxMode = false;
        this.drawTraceMode = false;
        this.pinSilkscreenMode = false;
        if (this.stageViewMode !== "overview") {
          this.stageViewMode = "overview";
        }
        this.resetStageZoom();
        window.dispatchEvent(new CustomEvent("beaker-stage-box-reset", { detail: {} }));
        this.$nextTick(() => this.scrollSelectedPillIntoView());
      },

      scrollSelectedPillIntoView() {
        if (typeof this.scrollActivePillIntoView !== "function") return;
        if (this.fullImageSelected) {
          this.scrollActivePillIntoView(".visual-selection-pill-full");
        } else {
          this.scrollActivePillIntoView(".visual-selection-pill.is-selected");
        }
      },

      // ------------------------------------------------------------------
      // OCR Token Pills & Offline KiCad / Custom Footprint Preview
      // ------------------------------------------------------------------
      toggleOcrApplyTarget() {
        this.ocrApplyTarget = this.ocrApplyTarget === "mpn" ? "both" : "mpn";
      },

      applyActiveOcrToken(tokenValue) {
        var comp = this.activeComponent;
        var clean = String(tokenValue || "").trim();
        if (!comp || !clean || !this.canEdit) return;
        comp.mpn = clean;
        if (this.ocrApplyTarget !== "mpn") {
          comp.part_name = clean;
        }
        this.scheduleAutoSave();
      },

      isActiveOcrTokenApplied(tokenValue) {
        var comp = this.activeComponent;
        var clean = String(tokenValue || "").trim();
        if (!comp || !clean) return false;
        if (this.ocrApplyTarget === "mpn") {
          return String(comp.mpn || "").trim() === clean;
        }
        return String(comp.mpn || "").trim() === clean && String(comp.part_name || "").trim() === clean;
      },

      async ensureActiveFootprintResolved() {
        var comp = this.activeComponent;
        var pkg = comp && comp.package ? String(comp.package).trim() : "";
        if (!pkg || this.footprintCache[pkg]) return;
        await this.resolvePackageToFootprint(pkg);
      },

      async resolvePackageToFootprint(pkgStr) {
        var clean = String(pkgStr || "").trim();
        if (!clean) return;
        var api = window.BeakerStudioCanvas;
        if (!api || typeof api.resolveFootprintPreview !== "function") return;
        var hit = await api.resolveFootprintPreview(clean, true);
        this.footprintCache = Object.assign({}, this.footprintCache, {
          [clean]: {
            id: hit.id || clean,
            imageUrl: hit.imageUrl || "",
            library: hit.library || "",
          },
        });
      },

      async onActiveFootprintInput(val) {
        var comp = this.activeComponent;
        if (!comp) return;
        var clean = String(val || "").trim();
        comp.package = clean;
        this.scheduleAutoSave();
        if (clean) {
          await this.resolvePackageToFootprint(clean);
        }
      },

      async openFootprintCatalog() {
        var comp = this.activeComponent;
        if (!comp || !this.canEdit) return;
        var dlg = this.$refs.pcbFpDialog;
        if (dlg && !dlg.open && typeof dlg.showModal === "function") {
          dlg.showModal();
        }
        var cur = String(comp.package || "").trim();
        this.fpQuery = cur.indexOf(":") !== -1 ? cur.split(":")[1] : cur;
        await this.searchFootprintCatalog();
      },

      closeFootprintCatalog() {
        var dlg = this.$refs.pcbFpDialog;
        if (dlg && dlg.open && typeof dlg.close === "function") {
          dlg.close();
        }
      },

      async setFootprintGroup(grp) {
        this.fpGroup = grp;
        await this.searchFootprintCatalog();
      },

      async searchFootprintCatalog() {
        this.fpLoading = true;
        try {
          var url =
            "/api/footprints/search?q=" +
            encodeURIComponent(this.fpQuery || "") +
            "&group=" +
            encodeURIComponent(this.fpGroup || "all") +
            "&limit=60";
          var res = await fetch(url);
          if (res.ok) {
            var data = await res.json();
            this.fpResults = Array.isArray(data.footprints) ? data.footprints : [];
          }
        } catch (_e) {
          this.fpResults = [];
        } finally {
          this.fpLoading = false;
        }
      },

      selectCatalogFootprint(fp) {
        var comp = this.activeComponent;
        if (!comp || !fp || !fp.id) return;
        comp.package = fp.id;
        this.footprintCache = Object.assign({}, this.footprintCache, {
          [fp.id]: {
            id: fp.id,
            imageUrl: fp.image_url || "",
            library: fp.library || "",
          },
        });
        this.closeFootprintCatalog();
        this.scheduleAutoSave();
      },

      // ------------------------------------------------------------------
      // Box Normalization & Live Canvas Measurement Badge Formatting
      // ------------------------------------------------------------------
      sanitizeClientDesignator(rawDes, rawComp, idx) {
        var des = String(rawDes || "").trim();
        if (des && des.indexOf("?") === -1 && !/^(unknown|unlabeled|unmarked|none|n\/a|null|-|tbd)$/i.test(des)) {
          return des;
        }
        var prefixMatch = des.match(/^([A-Za-z]+)\?+$/);
        var prefix = prefixMatch ? prefixMatch[1].toUpperCase() : "";
        var ocr = String((rawComp && rawComp.ocr_text) || "").trim();
        var cls = String((rawComp && (rawComp.component_class || rawComp.box_kind)) || "").toLowerCase();
        var pname = String((rawComp && rawComp.part_name) || "");
        var role = String((rawComp && rawComp.role) || "");
        var blob = (cls + " " + pname + " " + role + " " + ocr).toLowerCase();

        if (/^TP\d+[A-Z0-9_]*$/i.test(ocr)) return ocr.toUpperCase();
        if (
          /^(GND|AGND|DGND|PGND)$/i.test(ocr) ||
          (blob.indexOf("gnd") !== -1 && (cls === "test_point" || prefix === "TP" || blob.indexOf("pad") !== -1))
        ) {
          return "GND Pad";
        }
        if (
          cls === "test_point" ||
          prefix === "TP" ||
          blob.indexOf("testpad") !== -1 ||
          blob.indexOf("test point") !== -1 ||
          blob.indexOf("probe") !== -1
        ) {
          return "TP" + (idx + 1);
        }
        if (prefix === "LED" || blob.indexOf("led") !== -1) return "LED";
        if (prefix === "F" || blob.indexOf("fuse") !== -1 || blob.indexOf("ptc") !== -1) return "SMD Fuse";
        if (prefix === "C" || blob.indexOf("cap") !== -1 || blob.indexOf("mlcc") !== -1) return "SMD Cap";
        if (prefix === "R" || blob.indexOf("resistor") !== -1) return "SMD Res";
        if (prefix === "D" || blob.indexOf("diode") !== -1) return "SMD Diode";
        if (prefix === "L" || prefix === "FB" || blob.indexOf("inductor") !== -1 || blob.indexOf("ferrite") !== -1) {
          return "Inductor";
        }
        if (prefix === "Q" || blob.indexOf("mosfet") !== -1 || blob.indexOf("transistor") !== -1) return "MOSFET";
        if (prefix === "Y" || prefix === "X" || blob.indexOf("crystal") !== -1) return "Crystal";
        if (prefix === "U" || cls === "ic" || blob.indexOf("regulator") !== -1) return "SMD IC";
        return des && des.indexOf("?") === -1 ? des : "TP" + (idx + 1);
      },

      normalizeClientComponent(raw, idx) {
        var c = Object.assign({}, raw || {});
        c.id = c.id || "comp-" + idx + "-" + Date.now();
        c.designator = this.sanitizeClientDesignator(c.designator, c, idx);
        var cleanName = String(c.part_name || "Component").trim();
        if (cleanName.indexOf("?") !== -1 || /^unknown\b/i.test(cleanName)) {
          cleanName = c.designator === "GND Pad" ? "Ground Probe Pad" : c.designator;
        }
        c.part_name = cleanName;
        c.mpn = c.mpn || "";
        c.package = c.package || "";
        c.value = c.value || "";
        c.role = c.role || "Onboard Component";
        c.ocr_text = c.ocr_text || "";
        c.box_kind =
          c.box_kind ||
          (/^TP/i.test(c.designator) || /\bpad$/i.test(c.designator) ? "test_point" : "component");
        c.measured_voltage = c.measured_voltage || "";
        c.measured_resistance = c.measured_resistance || "";
        c.signal_note = c.signal_note || "";
        c.status = c.status || "untested";
        c.notes = c.notes || "";
        var b = c.bbox || {};
        c.bbox = {
          xmin: clamp(Number(b.xmin !== undefined ? b.xmin : 0.12), 0, 0.98),
          ymin: clamp(Number(b.ymin !== undefined ? b.ymin : 0.12), 0, 0.98),
          xmax: clamp(Number(b.xmax !== undefined ? b.xmax : 0.28), 0.02, 1),
          ymax: clamp(Number(b.ymax !== undefined ? b.ymax : 0.28), 0.02, 1),
        };
        return c;
      },

      formatBoxBadge(comp, idx) {
        if (!comp) return "";
        var parts = [comp.designator || "#" + ((idx || 0) + 1)];
        var v = String(comp.measured_voltage || "").trim();
        var r = String(comp.measured_resistance || "").trim();
        var s = String(comp.signal_note || "").trim();
        if (v) parts.push(v);
        if (r) parts.push(r);
        else if (!v && s) parts.push(s.length > 16 ? s.slice(0, 15) + "…" : s);

        var st = comp.status || "untested";
        var suffix =
          st === "ok" ? " [OK]" : st === "warning" ? " [WARN]" : st === "fault" ? " [FAULT]" : "";
        return parts.join(" · ") + suffix;
      },

      // ------------------------------------------------------------------
      // LocalStorage + Server Session Persistence & Auto-Save
      // ------------------------------------------------------------------
      localDraftKey() {
        return "beaker.pcb_inspector.draft." + String(this.userId || 1);
      },

      buildViewportSnapshot() {
        var vp = this.stageViewport || {};
        return {
          zoomRatio: Number((Number(vp.zoomScale) || 1).toFixed(4)),
          panRatioX: Number((Number(vp.panRatioX) || 0).toFixed(4)),
          panRatioY: Number((Number(vp.panRatioY) || 0).toFixed(4)),
          rotationDeg: this.rotationDeg % 360,
          highContrast: Boolean(this.macroHighContrast),
          viewMode: this.stageViewMode || "overview",
          selectedCompIdx: this.selectedCompIdx,
          rightTab: this.rightTab,
          showComponents: Boolean(this.showComponents),
          showSilkscreen: Boolean(this.showSilkscreen),
          showTraces: Boolean(this.showTraces),
        };
      },

      applyViewportSnapshot(vp) {
        if (!vp || typeof vp !== "object") return;
        if (typeof vp.rotationDeg === "number") {
          this.rotationDeg = ((vp.rotationDeg % 360) + 360) % 360;
          this.macroRotation = this.rotationDeg;
        }
        if (typeof vp.highContrast === "boolean") {
          this.macroHighContrast = vp.highContrast;
        }
        if (typeof vp.showComponents === "boolean") this.showComponents = vp.showComponents;
        if (typeof vp.showSilkscreen === "boolean") this.showSilkscreen = vp.showSilkscreen;
        if (typeof vp.showTraces === "boolean") this.showTraces = vp.showTraces;
        if (typeof vp.rightTab === "string" && vp.rightTab) this.rightTab = vp.rightTab;
        if (
          typeof vp.selectedCompIdx === "number" &&
          vp.selectedCompIdx >= 0 &&
          vp.selectedCompIdx < this.components.length
        ) {
          this.selectedCompIdx = vp.selectedCompIdx;
        }

        var zScale = Math.max(1, Number(vp.zoomRatio || vp.zoomScale) || 1);
        var pRx = Number(vp.panRatioX) || 0;
        var pRy = Number(vp.panRatioY) || 0;
        this.stageViewport = {
          zoomScale: zScale,
          panRatioX: pRx,
          panRatioY: pRy,
          focusedBoxIdx: null,
          groupCursorMap: {},
        };

        if (vp.viewMode === "loupe" && this.activeComponent) {
          this.stageViewMode = "loupe";
          this.$nextTick(() => this.renderLoupeCanvas());
        } else {
          this.stageViewMode = "overview";
          this.$nextTick(() => {
            window.dispatchEvent(
              new CustomEvent("beaker-stage-restore-viewport", {
                detail: this.stageViewport,
              })
            );
          });
        }
      },

      writeLocalSnapshot() {
        if (!this.hasActiveBoard) return;
        try {
          var snap = {
            updatedAt: Date.now(),
            analysisId: this.analysisId,
            boardTitle: this.boardTitle,
            boardRevision: this.boardRevision,
            boardSummary: this.boardSummary,
            analysisSource: this.analysisSource,
            projectId: this.projectId,
            itemId: this.itemId,
            imagePath: this.imagePath,
            components: this.components,
            silkscreenMarkers: this.silkscreenMarkers,
            traceOverlays: this.traceOverlays,
            notesMd: this.notesMd,
            viewport: this.buildViewportSnapshot(),
          };
          window.localStorage.setItem(this.localDraftKey(), JSON.stringify(snap));
        } catch (_e) {}
      },

      clearLocalSnapshot() {
        try {
          window.localStorage.removeItem(this.localDraftKey());
        } catch (_e) {}
      },

      tryRestoreLocalDraftFallback() {
        try {
          var raw = window.localStorage.getItem(this.localDraftKey());
          if (!raw) return;
          var snap = JSON.parse(raw);
          if (!snap || typeof snap !== "object") return;
          if (!snap.imagePath && (!Array.isArray(snap.components) || snap.components.length === 0)) {
            return;
          }
          this.applyAnalysisPayload(
            {
              id: snap.analysisId || null,
              title: snap.boardTitle || "PCB Analysis",
              board_revision: snap.boardRevision || "",
              board_summary: snap.boardSummary || "",
              analysis_source: snap.analysisSource || "vision_llm",
              project_id: snap.projectId || null,
              item_id: snap.itemId || null,
              image_path: snap.imagePath || "",
              components: snap.components || [],
              silkscreen_markers: snap.silkscreenMarkers || [],
              trace_overlays: snap.traceOverlays || [],
              notes_md: snap.notesMd || "",
            },
            snap.viewport || null
          );
        } catch (_e) {}
      },

      scheduleAutoSave() {
        if (this.hydrating || !this.hasActiveBoard) return;
        this.writeLocalSnapshot();
        if (!this.canSave || !this.canEdit) return;
        this.autoSaveDirty = true;
        this.autoSaveState = "saving";
        if (this.autoSaveTimer) clearTimeout(this.autoSaveTimer);
        var self = this;
        this.autoSaveTimer = setTimeout(function () {
          self.saveAnalysis({ silent: true });
        }, 420);
      },

      scheduleViewportSync() {
        if (this.hydrating || !this.hasActiveBoard) return;
        this.writeLocalSnapshot();
        if (!this.canSave || !this.analysisId) return;
        if (this.viewportSyncTimer) clearTimeout(this.viewportSyncTimer);
        var self = this;
        this.viewportSyncTimer = setTimeout(function () {
          self.viewportSyncTimer = null;
          if (self.hydrating || !self.hasActiveBoard || !self.analysisId) return;
          fetch("/api/pcb-inspector/session/viewport", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              analysis_id: self.analysisId,
              viewport_state: self.buildViewportSnapshot(),
            }),
          }).catch(function () {});
        }, 480);
      },

      flushPendingPersistence() {
        if (!this.hasActiveBoard) return;
        this.writeLocalSnapshot();
        if (!this.canSave || !this.canEdit) return;
        if (this.autoSaveTimer) {
          clearTimeout(this.autoSaveTimer);
          this.autoSaveTimer = null;
        }
        if (this.viewportSyncTimer) {
          clearTimeout(this.viewportSyncTimer);
          this.viewportSyncTimer = null;
        }
        if (this.autoSaveDirty) {
          this.saveAnalysis({ silent: true, keepalive: true });
        } else if (this.analysisId) {
          try {
            fetch("/api/pcb-inspector/session/viewport", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                analysis_id: this.analysisId,
                viewport_state: this.buildViewportSnapshot(),
              }),
              keepalive: true,
            }).catch(function () {});
          } catch (_e) {}
        }
      },

      // ------------------------------------------------------------------
      // Payload Hydration & Session Lifecycle
      // ------------------------------------------------------------------
      applyAnalysisPayload(data, viewportState) {
        if (!data) return;
        this.hydrating = true;
        try {
          this.analysisId = data.id || null;
          this.boardTitle = data.title || data.board_title || "PCB Analysis";
          this.boardRevision = data.board_revision || "";
          this.boardSummary = data.board_summary || "";
          this.analysisSource = data.analysis_source || "vision_llm";
          if (data.project_id !== undefined && data.project_id !== null) {
            this.projectId = String(data.project_id);
            if (!this.targetBomProjectId) {
              this.targetBomProjectId = String(data.project_id);
            }
          }
          if (data.item_id !== undefined && data.item_id !== null) {
            this.itemId = data.item_id;
          }
          if (data.image_path) {
            this.imagePath = data.image_path;
            this.stagedDataUrl = "";
            this.revokeStagedBlobUrl();
            this.selectedFile = null;
          }
          var rawComps = Array.isArray(data.components)
            ? data.components
            : Array.isArray(data.subcomponents)
            ? data.subcomponents
            : [];
          var self = this;
          this.components = rawComps.map(function (c, i) {
            return self.normalizeClientComponent(c, i);
          });
          this.silkscreenMarkers = Array.isArray(data.silkscreen_markers)
            ? data.silkscreen_markers
            : [];
          this.traceOverlays = Array.isArray(data.trace_overlays)
            ? data.trace_overlays
            : [];
          if (typeof data.notes_md === "string") {
            this.notesMd = data.notes_md;
          }
          if (typeof data.can_edit === "boolean") {
            this.canEdit = data.can_edit;
          }
          this.selectedCompIdx = this.components.length > 0 ? 0 : null;
          this.selectedSilkIdx = null;
          this.fullImageSelected = false;
          this.autoSaveState = "saved";
          this.autoSaveDirty = false;

          var effViewport = viewportState || null;
          try {
            var localRaw = window.localStorage.getItem(this.localDraftKey());
            if (localRaw) {
              var localSnap = JSON.parse(localRaw);
              if (localSnap && localSnap.analysisId === this.analysisId && localSnap.viewport) {
                if (!effViewport || Object.keys(effViewport).length === 0) {
                  effViewport = localSnap.viewport;
                }
              }
            }
          } catch (_e) {}

          if (effViewport && Object.keys(effViewport).length > 0) {
            this.pendingRestoredViewport = effViewport;
          } else {
            this.rotationDeg = 0;
            this.macroRotation = 0;
            this.stageViewMode = "overview";
            this.stageViewport = {
              zoomScale: 1,
              panRatioX: 0,
              panRatioY: 0,
              focusedBoxIdx: null,
              groupCursorMap: {},
            };
            window.dispatchEvent(new CustomEvent("beaker-stage-reset-zoom"));
          }
        } finally {
          this.hydrating = false;
        }
        this.writeLocalSnapshot();
        this.$nextTick(() => {
          this.renderMiniCrop();
          this.ensureActiveFootprintResolved();
        });
      },

      revokeStagedBlobUrl() {
        if (this.stagedBlobUrl) {
          try {
            URL.revokeObjectURL(this.stagedBlobUrl);
          } catch (_e) {}
          this.stagedBlobUrl = "";
        }
      },

      showFeedback(kind, message, autoHideMs) {
        if (this.toastTimer) {
          clearTimeout(this.toastTimer);
          this.toastTimer = null;
        }
        this.toastKind = kind || "success";
        if (kind === "error") {
          this.errorMsg = message || "";
          this.statusMsg = "";
        } else {
          this.statusMsg = message || "";
          this.errorMsg = "";
        }
        if (autoHideMs && autoHideMs > 0) {
          var self = this;
          this.toastTimer = setTimeout(function () {
            if (kind === "error") self.errorMsg = "";
            else self.statusMsg = "";
            self.toastTimer = null;
          }, autoHideMs);
        }
      },

      beginAnalysisState(mode) {
        if (this.analysisTimer) {
          clearInterval(this.analysisTimer);
          this.analysisTimer = null;
        }
        var ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
        this.analysisAbortController = ctrl;
        this.analysisMode = mode === "region" ? "region" : "board";
        this.elapsedSeconds = 0;
        this.drawBoxMode = false;
        this.drawTraceMode = false;
        this.pinSilkscreenMode = false;
        this.studioSavedOpen = false;
        this.fpModalOpen = false;
        this.isAnalyzing = true;
        this.analyzing = this.analysisMode === "board";
        this.analyzingRegion = this.analysisMode === "region";
        this.errorMsg = "";
        this.statusMsg = "";
        var startedAt = Date.now();
        var self = this;
        this.analysisTimer = setInterval(function () {
          self.elapsedSeconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        }, 250);
        return ctrl;
      },

      endAnalysisState() {
        if (this.analysisTimer) {
          clearInterval(this.analysisTimer);
          this.analysisTimer = null;
        }
        this.analysisAbortController = null;
        this.isAnalyzing = false;
        this.analyzing = false;
        this.analyzingRegion = false;
      },

      cancelAnalysis() {
        if (!this.isAnalyzing) return;
        var mode = this.analysisMode;
        var ctrl = this.analysisAbortController;
        if (ctrl) {
          try {
            ctrl.abort();
          } catch (_e) {}
        }
        this.endAnalysisState();
        if (mode === "board" && (this.stagedBlobUrl || this.stagedDataUrl || this.imagePath) && !this.boardTitle) {
          this.boardTitle = this.selectedFileName
            ? this.selectedFileName.replace(/\.[^.]+$/, "")
            : "PCB Draft";
        }
        this.showFeedback("warning", this.t("analysis_cancelled_msg", "Vision-LLM analysis cancelled."), 6000);
      },

      async startNewSession() {
        if (this.isAnalyzing) return;
        if (this.autoSaveTimer) {
          clearTimeout(this.autoSaveTimer);
          this.autoSaveTimer = null;
        }
        if (this.viewportSyncTimer) {
          clearTimeout(this.viewportSyncTimer);
          this.viewportSyncTimer = null;
        }
        if (this.autoSaveDirty && this.canSave && this.canEdit && this.hasActiveBoard) {
          try {
            await this.saveAnalysis({ silent: true });
          } catch (_e) {}
        }
        this.stopWebcam();
        this.clearLocalSnapshot();
        this.revokeStagedBlobUrl();
        try {
          await fetch("/api/pcb-inspector/session/dismiss", { method: "POST" });
        } catch (_e) {}

        this.hydrating = true;
        this.analysisId = null;
        this.boardTitle = "";
        this.boardRevision = "";
        this.boardSummary = "";
        this.imagePath = "";
        this.stagedDataUrl = "";
        this.selectedFile = null;
        this.selectedFileName = "";
        this.boardQuery = "";
        this.boardHintOpen = false;
        this.components = [];
        this.silkscreenMarkers = [];
        this.traceOverlays = [];
        this.notesMd = "";
        this.selectedCompIdx = null;
        this.selectedSilkIdx = null;
        this.fullImageSelected = false;
        this.stageViewMode = "overview";
        this.drawBoxMode = false;
        this.drawTraceMode = false;
        this.pinSilkscreenMode = false;
        this.statusMsg = "";
        this.errorMsg = "";
        this.hydrating = false;

        if (window.history && window.history.replaceState) {
          window.history.replaceState({}, "", "/tools/pcb-inspector");
        }
      },

      onFileDrop(evt) {
        this.dropHover = false;
        if (this.isAnalyzing) return;
        var files = evt && evt.dataTransfer && evt.dataTransfer.files;
        if (!files || !files.length) return;
        this.stageFileAndAnalyze(files[0], true);
      },

      onFileSelected(evt, autoAnalyze) {
        if (this.isAnalyzing) {
          if (evt && evt.target) evt.target.value = "";
          return;
        }
        var file = evt && evt.target && evt.target.files ? evt.target.files[0] : null;
        if (!file) return;
        this.stageFileAndAnalyze(file, autoAnalyze !== false);
        if (evt.target) evt.target.value = "";
      },

      stageFileAndAnalyze(file, autoAnalyze) {
        if (this.isAnalyzing) return;
        this.selectedFile = file;
        this.selectedFileName = file.name;
        this.revokeStagedBlobUrl();
        if (typeof URL !== "undefined" && URL.createObjectURL) {
          try {
            this.stagedBlobUrl = URL.createObjectURL(file);
          } catch (_e) {
            this.stagedBlobUrl = "";
          }
        }
        var reader = new FileReader();
        reader.onload = (e) => {
          var dataUrl = String((e && e.target && e.target.result) || "");
          if (!this.imagePath && dataUrl) {
            this.stagedDataUrl = dataUrl;
          }
          if (autoAnalyze && !this.stagedBlobUrl && !this.isAnalyzing) {
            this.analyzeBoard();
          }
        };
        reader.readAsDataURL(file);
        if (autoAnalyze && this.stagedBlobUrl) {
          this.analyzeBoard();
        }
      },

      async toggleWebcam() {
        if (this.webcamOpen) {
          this.stopWebcam();
          return;
        }
        this.errorMsg = "";
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
          this.errorMsg = "Webcam API (getUserMedia) is not available in this browser.";
          return;
        }
        try {
          var stream = await navigator.mediaDevices.getUserMedia({
            video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 } },
            audio: false,
          });
          this.webcamStream = stream;
          this.webcamOpen = true;
          this.$nextTick(() => {
            var videoEl = this.$refs.webcamVideo;
            if (videoEl) {
              videoEl.srcObject = stream;
              videoEl.play().catch(function () {});
            }
          });
        } catch (err) {
          this.errorMsg = "Could not start camera: " + String((err && err.message) || err);
        }
      },

      snapWebcam(autoAnalyze) {
        if (this.isAnalyzing) return;
        var videoEl = this.$refs.webcamVideo;
        if (!videoEl || !videoEl.videoWidth) return;
        var maxEdge = 1600;
        var vw = videoEl.videoWidth;
        var vh = videoEl.videoHeight;
        var scale = Math.max(vw, vh) > maxEdge ? maxEdge / Math.max(vw, vh) : 1;
        var canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(vw * scale));
        canvas.height = Math.max(1, Math.round(vh * scale));
        var ctx = canvas.getContext("2d");
        ctx.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
        this.revokeStagedBlobUrl();
        this.stagedDataUrl = canvas.toDataURL("image/jpeg", 0.92);
        this.selectedFile = null;
        this.selectedFileName = "webcam_pcb_snapshot.jpg";
        this.stopWebcam();
        if (autoAnalyze !== false) {
          this.analyzeBoard();
        }
      },

      stopWebcam() {
        if (this.webcamStream) {
          this.webcamStream.getTracks().forEach(function (t) {
            t.stop();
          });
          this.webcamStream = null;
        }
        this.webcamOpen = false;
      },

      async analyzeBoard() {
        if (this.isAnalyzing) return;
        var ctrl = this.beginAnalysisState("board");
        try {
          var fd = new FormData();
          fd.append("board_query", this.boardQuery || "");
          fd.append("auto_save", "true");
          if (this.projectId) fd.append("project_id", String(this.projectId));
          if (this.itemId) fd.append("item_id", String(this.itemId));
          if (this.selectedFile) {
            fd.append("file", this.selectedFile);
          } else if (this.stagedDataUrl) {
            fd.append("image_data_url", this.stagedDataUrl);
          } else if (this.imagePath) {
            fd.append("existing_image_path", this.imagePath);
          }

          var resp = await fetch("/api/pcb-inspector/analyze", {
            method: "POST",
            body: fd,
            signal: ctrl ? ctrl.signal : undefined,
          });
          var payload = await resp.json();
          if (!resp.ok || !payload.ok) {
            this.showFeedback("error", payload.detail || payload.error || "PCB analysis failed.");
            return;
          }
          this.applyAnalysisPayload(payload.analysis, null);
          await this.refreshSavedList();
          if (this.components.length === 0 && this.silkscreenMarkers.length === 0) {
            this.showFeedback(
              "warning",
              this.t(
                "board_zero_new_msg",
                "0 components auto-detected — draw boxes manually or add a board hint."
              ),
              7000
            );
          }
        } catch (err) {
          if ((err && err.name === "AbortError") || (ctrl && ctrl.signal && ctrl.signal.aborted)) {
            if (!this.statusMsg && !this.errorMsg) {
              this.showFeedback("warning", this.t("analysis_cancelled_msg", "Vision-LLM analysis cancelled."), 6000);
            }
            return;
          }
          this.showFeedback("error", String((err && err.message) || err));
        } finally {
          if (this.analysisAbortController === ctrl) {
            this.endAnalysisState();
          }
        }
      },

      // ------------------------------------------------------------------
      // Targeted Zoom-Region Re-Analysis (POST /tools/pcb-inspector/analyze-region)
      // ------------------------------------------------------------------
      computeVisibleRoi() {
        var vpEl = this.$el ? this.$el.querySelector('[data-testid="pcb-stage-viewport"]') : null;
        var stEl = vpEl ? vpEl.querySelector(".photo-bbox-stage") : null;
        if (vpEl && stEl) {
          var vpRect = vpEl.getBoundingClientRect();
          var stRect = stEl.getBoundingClientRect();
          if (vpRect.width > 10 && vpRect.height > 10 && stRect.width > 10 && stRect.height > 10) {
            var corners = [
              [vpRect.left, vpRect.top],
              [vpRect.right, vpRect.top],
              [vpRect.right, vpRect.bottom],
              [vpRect.left, vpRect.bottom],
            ];
            var api = window.BeakerStudioCanvas;
            var xs = [];
            var ys = [];
            for (var i = 0; i < corners.length; i++) {
              var pt =
                api && typeof api.clientPointToStageNormalized === "function"
                  ? api.clientPointToStageNormalized(
                      corners[i][0],
                      corners[i][1],
                      stRect,
                      this.rotationDeg
                    )
                  : {
                      x: clamp((corners[i][0] - stRect.left) / stRect.width, 0, 1),
                      y: clamp((corners[i][1] - stRect.top) / stRect.height, 0, 1),
                    };
              if (pt) {
                xs.push(pt.x);
                ys.push(pt.y);
              }
            }
            if (xs.length === 4) {
              var x0 = clamp(Math.min.apply(null, xs), 0.0, 0.96);
              var y0 = clamp(Math.min.apply(null, ys), 0.0, 0.96);
              var x1 = clamp(Math.max.apply(null, xs), x0 + 0.04, 1.0);
              var y1 = clamp(Math.max.apply(null, ys), y0 + 0.04, 1.0);
              return {
                x: Number(x0.toFixed(4)),
                y: Number(y0.toFixed(4)),
                w: Number((x1 - x0).toFixed(4)),
                h: Number((y1 - y0).toFixed(4)),
              };
            }
          }
        }

        // Fallback analytical ROI from stageViewport
        var z = Math.max(1, this.stageZoomScaleVal());
        var span = clamp(1 / z, 0.08, 1.0);
        var cx = clamp(0.5 - Number((this.stageViewport && this.stageViewport.panRatioX) || 0) / z, 0.04, 0.96);
        var cy = clamp(0.5 - Number((this.stageViewport && this.stageViewport.panRatioY) || 0) / z, 0.04, 0.96);
        var fx0 = clamp(cx - span * 0.5, 0, 0.96);
        var fy0 = clamp(cy - span * 0.5, 0, 0.96);
        return {
          x: Number(fx0.toFixed(4)),
          y: Number(fy0.toFixed(4)),
          w: Number(clamp(span, 0.04, 1 - fx0).toFixed(4)),
          h: Number(clamp(span, 0.04, 1 - fy0).toFixed(4)),
        };
      },

      extractClientRoiDataUrl(roi) {
        var img = this.$refs.boardImg;
        if (!img || !img.complete || !img.naturalWidth || !img.naturalHeight) return "";
        try {
          var nw = img.naturalWidth;
          var nh = img.naturalHeight;
          var sx = clamp(Math.round(roi.x * nw), 0, nw - 2);
          var sy = clamp(Math.round(roi.y * nh), 0, nh - 2);
          var sw = clamp(Math.round(roi.w * nw), 2, nw - sx);
          var sh = clamp(Math.round(roi.h * nh), 2, nh - sy);
          var maxEdge = 1600;
          var scale = Math.max(sw, sh) > maxEdge ? maxEdge / Math.max(sw, sh) : 1;
          var canvas = document.createElement("canvas");
          canvas.width = Math.max(2, Math.round(sw * scale));
          canvas.height = Math.max(2, Math.round(sh * scale));
          var ctx = canvas.getContext("2d");
          ctx.drawImage(img, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
          return canvas.toDataURL("image/jpeg", 0.92);
        } catch (_e) {
          return "";
        }
      },

      deduplicateClientComponents(list) {
        var api = window.BeakerStudioCanvas;
        var out = [];
        for (var i = 0; i < list.length; i++) {
          var cand = list[i];
          var dup = false;
          for (var j = 0; j < out.length; j++) {
            var iou =
              api && typeof api.computeBoxIou === "function"
                ? api.computeBoxIou(cand.bbox, out[j].bbox)
                : 0;
            if (iou > 0.45) {
              dup = true;
              break;
            }
          }
          if (!dup) out.push(cand);
        }
        return out;
      },

      async analyzeZoomRegion() {
        if (this.isAnalyzing || this.analyzingRegion) return;
        var ctrl = this.beginAnalysisState("region");
        try {
          var roi = this.computeVisibleRoi();
          var cropDataUrl = !this.imagePath ? this.extractClientRoiDataUrl(roi) : "";
          var resp = await fetch("/tools/pcb-inspector/analyze-region", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            signal: ctrl ? ctrl.signal : undefined,
            body: JSON.stringify({
              analysis_id: this.analysisId,
              image_path: this.imagePath || null,
              crop_data_url: cropDataUrl || null,
              roi: roi,
              board_query: this.boardTitle || this.boardQuery || "",
              existing_components: this.components,
              existing_silkscreen_markers: this.silkscreenMarkers,
            }),
          });
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.showFeedback("error", data.detail || "Zoom region analysis failed.");
            return;
          }
          var prevCount = this.components.length;
          var prevSilkCount = this.silkscreenMarkers.length;
          var self = this;
          var normalized = (data.components || []).map(function (c, i) {
            return self.normalizeClientComponent(c, i);
          });
          this.components = this.deduplicateClientComponents(normalized);
          this.silkscreenMarkers = Array.isArray(data.silkscreen_markers)
            ? data.silkscreen_markers
            : this.silkscreenMarkers;
          if (this.components.length > prevCount) {
            this.fullImageSelected = false;
            this.selectedCompIdx = prevCount;
          }
          var addedComps = Math.max(0, this.components.length - prevCount);
          var addedSilks = Math.max(0, this.silkscreenMarkers.length - prevSilkCount);
          var addedTotal = addedComps + addedSilks;
          if (addedTotal > 0) {
            this.showFeedback(
              "success",
              this.t("roi_added_msg", "+{count} new item(s) added from zoomed region.").replace(
                "{count}",
                String(addedTotal)
              ),
              6000
            );
          } else {
            this.showFeedback(
              "warning",
              this.t(
                "roi_zero_new_msg",
                "Zoom region analyzed — 0 new items found (all visible elements already mapped)."
              ),
              7000
            );
          }
          this.scheduleAutoSave();
          this.$nextTick(() => {
            this.renderMiniCrop();
            this.ensureActiveFootprintResolved();
          });
        } catch (err) {
          if ((err && err.name === "AbortError") || (ctrl && ctrl.signal && ctrl.signal.aborted)) {
            if (!this.statusMsg && !this.errorMsg) {
              this.showFeedback("warning", this.t("analysis_cancelled_msg", "Vision-LLM analysis cancelled."), 6000);
            }
            return;
          }
          this.showFeedback("error", String((err && err.message) || err));
        } finally {
          if (this.analysisAbortController === ctrl) {
            this.endAnalysisState();
          }
        }
      },

      // ------------------------------------------------------------------
      // Save / Load / Delete Saved Boards
      // ------------------------------------------------------------------
      async saveAnalysis(opts) {
        var options = opts || {};
        if (!this.canSave || !this.canEdit || !this.hasActiveBoard) return;
        this.saving = true;
        this.autoSaveState = "saving";
        if (!options.silent) {
          this.errorMsg = "";
          this.statusMsg = "";
        }
        try {
          var body = {
            title: (this.boardTitle || this.boardQuery || "Untitled PCB Analysis").trim(),
            board_revision: (this.boardRevision || "").trim() || null,
            board_summary: (this.boardSummary || "").trim() || null,
            project_id: this.projectId ? parseInt(this.projectId, 10) : null,
            item_id: this.itemId ? parseInt(String(this.itemId), 10) : null,
            image_path: this.imagePath || null,
            components: this.components,
            silkscreen_markers: this.silkscreenMarkers,
            trace_overlays: this.traceOverlays,
            notes_md: this.notesMd || "",
            analysis_source: this.analysisSource || "vision_llm",
            viewport_state: this.buildViewportSnapshot(),
          };
          var url = this.analysisId
            ? "/api/pcb-inspector/analyses/" + this.analysisId
            : "/api/pcb-inspector/analyses";
          var method = this.analysisId ? "PUT" : "POST";
          var resp = await fetch(url, {
            method: method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
            keepalive: Boolean(options.keepalive),
          });
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            if (!options.silent) {
              this.errorMsg = data.detail || "Failed to save PCB analysis.";
            }
            return;
          }
          var isFirstCreate = !this.analysisId;
          this.analysisId = data.analysis.id;
          this.autoSaveDirty = false;
          this.autoSaveState = "saved";
          this.writeLocalSnapshot();
          if (isFirstCreate) {
            await this.refreshSavedList();
          } else {
            this.updateLocalSavedSummary();
          }
          if (!options.silent) {
            this.statusMsg = "Saved PCB analysis #" + this.analysisId + ".";
          }
        } catch (err) {
          if (!options.silent) {
            this.errorMsg = String((err && err.message) || err);
          }
        } finally {
          this.saving = false;
        }
      },

      updateLocalSavedSummary() {
        if (!this.analysisId) return;
        for (var i = 0; i < this.savedAnalyses.length; i++) {
          if (this.savedAnalyses[i].id === this.analysisId) {
            this.savedAnalyses[i].title = this.boardTitle || this.savedAnalyses[i].title;
            this.savedAnalyses[i].components_count = this.components.length;
            this.savedAnalyses[i].silkscreen_count = this.silkscreenMarkers.length;
            this.savedAnalyses[i].traces_count = this.traceOverlays.length;
            return;
          }
        }
      },

      async refreshSavedList() {
        try {
          var resp = await fetch("/api/pcb-inspector/analyses");
          var data = await resp.json();
          if (resp.ok && data.ok && Array.isArray(data.analyses)) {
            this.savedAnalyses = data.analyses.map(function (a) {
              return {
                id: a.id,
                title: a.title,
                board_revision: a.board_revision || "",
                project_id: a.project_id,
                components_count: a.components_count || 0,
                silkscreen_count: a.silkscreen_count || 0,
                traces_count: a.traces_count || 0,
                created_at: (a.created_at || "").slice(0, 16).replace("T", " "),
              };
            });
          }
        } catch (_e) {}
      },

      async loadSavedAnalysis(id) {
        this.flushPendingPersistence();
        this.errorMsg = "";
        this.statusMsg = "";
        try {
          var resp = await fetch("/api/pcb-inspector/analyses/" + id + "?activate=true");
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Could not load PCB analysis.";
            return;
          }
          this.applyAnalysisPayload(data.analysis, null);
          this.savedListOpen = false;
          this.studioSavedOpen = false;
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        }
      },

      async deleteSavedAnalysis(id) {
        const confirmed =
          typeof window.beakerConfirm === "function"
            ? await window.beakerConfirm({
                message: "Delete saved PCB analysis #" + id + "?",
                confirmText:
                  typeof window.beakerT === "function" && window.beakerT("common.delete") !== "common.delete"
                    ? window.beakerT("common.delete")
                    : "Delete",
                tone: "danger",
              })
            : window.confirm("Delete saved PCB analysis #" + id + "?");
        if (!confirmed) return;
        try {
          var resp = await fetch("/api/pcb-inspector/analyses/" + id, { method: "DELETE" });
          if (resp.ok) {
            if (this.analysisId === id) {
              await this.startNewSession();
            }
            await this.refreshSavedList();
          }
        } catch (_e) {}
      },

      // ------------------------------------------------------------------
      // Image Load, Loupe Rendering, Box Creation & Keyboard Shortcuts
      // ------------------------------------------------------------------
      onBoardImageLoaded(evt) {
        var img = (evt && evt.target) || this.$refs.boardImg;
        if (img && img.naturalWidth && img.naturalHeight) {
          this.boardNaturalW = img.naturalWidth;
          this.boardNaturalH = img.naturalHeight;
          if (this.pendingRestoredViewport) {
            this.applyViewportSnapshot(this.pendingRestoredViewport);
            this.pendingRestoredViewport = null;
          }
          this.renderMiniCrop();
          if (this.stageViewMode === "loupe") this.renderLoupeCanvas();
        }
      },

      onWindowResize() {
        if (!this.hasActiveBoard) return;
        if (this.stageViewMode === "loupe") {
          this.$nextTick(() => this.renderLoupeCanvas());
        }
      },

      renderMiniCrop() {
        var canvas = this.$refs.headerCropCanvas;
        var comp = this.activeComponent;
        if (!canvas) return;
        var img = this.$refs.boardImg;
        var api = window.BeakerStudioCanvas;
        if (api && typeof api.renderHeaderMiniCrop === "function") {
          api.renderHeaderMiniCrop(
            canvas,
            img && img.complete ? img : null,
            comp ? comp.bbox : null,
            54,
            comp ? comp.designator : "#"
          );
        }
      },

      renderLoupeCanvas() {
        this.renderMiniCrop();
        var canvas = this.$refs.macroCanvas;
        var img = this.$refs.boardImg;
        var comp = this.activeComponent;
        if (!canvas || !comp || !comp.bbox) return;
        var api = window.BeakerStudioCanvas;
        var dims = this.loupeStageDimensions();
        if (api && typeof api.renderMacroLoupeCanvas === "function" && img && img.complete && img.naturalWidth) {
          var metrics = api.renderMacroLoupeCanvas(
            canvas,
            img,
            comp.bbox,
            dims.stageW,
            dims.stageH,
            this.macroRotation
          );
          if (metrics) {
            this.loupeBaseFitScale = metrics.fitScale;
            this.loupeCropFitScale = metrics.initialScale;
            this.loupeBaseCssW = metrics.baseCssW;
            this.loupeBaseCssH = metrics.baseCssH;
          }
        }
      },

      toggleDrawBoxMode() {
        if (!this.canEdit || this.isAnalyzing) return;
        this.setStageViewMode("overview");
        this.drawTraceMode = false;
        this.pinSilkscreenMode = false;
        this.drawBoxMode = !this.drawBoxMode;
      },

      createManualBox(xmin, ymin, xmax, ymax) {
        this.pushBoxUndoSnapshot();
        var tpIdx = 1;
        var existingDes = {};
        for (var i = 0; i < this.components.length; i++) {
          existingDes[String(this.components[i].designator || "").toUpperCase()] = true;
        }
        while (existingDes["TP" + tpIdx]) {
          tpIdx++;
        }
        var newComp = this.normalizeClientComponent(
          {
            id: "comp-manual-" + Date.now(),
            designator: "TP" + tpIdx,
            part_name: "Testpoint TP" + tpIdx,
            mpn: "",
            package: "PAD",
            role: "Manual Probe / Component Box",
            box_kind: "test_point",
            status: "untested",
            measured_voltage: "",
            measured_resistance: "",
            signal_note: "",
            notes: "",
            confidence: 1.0,
            bbox: {
              xmin: Number(xmin.toFixed(4)),
              ymin: Number(ymin.toFixed(4)),
              xmax: Number(xmax.toFixed(4)),
              ymax: Number(ymax.toFixed(4)),
            },
          },
          this.components.length
        );
        this.components.push(newComp);
        this.fullImageSelected = false;
        this.selectedCompIdx = this.components.length - 1;
        this.selectedSilkIdx = null;
        this.rightTab = "components";
        this.scheduleAutoSave();
        this.$nextTick(() => {
          this.renderMiniCrop();
          this.ensureActiveFootprintResolved();
        });
      },

      deleteBox(idx) {
        if (this.isAnalyzing || idx === null || idx < 0 || idx >= this.components.length) return;
        this.pushBoxUndoSnapshot();
        var removed = this.components.splice(idx, 1)[0];
        if (removed) {
          this._lastDeletedCompUndo = {
            idx: idx,
            comp: JSON.parse(JSON.stringify(removed)),
          };
        }
        if (this.components.length === 0) {
          this.selectedCompIdx = null;
          if (this.stageViewMode === "loupe") this.setStageViewMode("overview");
        } else {
          this.selectedCompIdx = Math.min(idx, this.components.length - 1);
        }
        this.scheduleAutoSave();
      },

      pushBoxUndoSnapshot() {
        try {
          this._boxUndoSnapshot = {
            components: JSON.parse(JSON.stringify(this.components || [])),
            selectedCompIdx: this.selectedCompIdx,
            selectedSilkIdx: this.selectedSilkIdx,
            fullImageSelected: Boolean(this.fullImageSelected),
          };
        } catch (_e) {}
      },

      showUndoToast() {
        if (typeof window.showBeakerToast === "function") {
          var msg =
            (typeof window.beakerT === "function" && window.beakerT("shortcuts.action_undone")) ||
            "Action undone";
          window.showBeakerToast(msg, { testId: "beaker-undo-toast" });
        }
      },

      undoDeleteBox() {
        if (this.isAnalyzing || !this.canEdit) return false;
        var snap = this._boxUndoSnapshot;
        if (snap) {
          this.components = snap.components;
          this.selectedCompIdx = snap.selectedCompIdx;
          this.selectedSilkIdx = snap.selectedSilkIdx;
          this.fullImageSelected = Boolean(snap.fullImageSelected);
          this._boxUndoSnapshot = null;
          this._lastDeletedCompUndo = null;
          this.renderMiniCrop();
          if (this.stageViewMode === "loupe") this.renderLoupeCanvas();
          this.scheduleAutoSave();
          this.showUndoToast();
          return true;
        }
        if (!this._lastDeletedCompUndo) return false;
        var u = this._lastDeletedCompUndo;
        var insertAt = Math.max(0, Math.min(u.idx, this.components.length));
        this.components.splice(insertAt, 0, u.comp);
        this.fullImageSelected = false;
        this.selectedSilkIdx = null;
        this.selectedCompIdx = insertAt;
        this._lastDeletedCompUndo = null;
        this.scheduleAutoSave();
        this.showUndoToast();
        return true;
      },

      cycleOverlayLayers() {
        if (this.showComponents && this.showSilkscreen && this.showTraces) {
          this.showComponents = true;
          this.showSilkscreen = false;
          this.showTraces = false;
        } else if (this.showComponents && !this.showSilkscreen && !this.showTraces) {
          this.showComponents = false;
          this.showSilkscreen = true;
          this.showTraces = false;
        } else if (!this.showComponents && this.showSilkscreen && !this.showTraces) {
          this.showComponents = false;
          this.showSilkscreen = false;
          this.showTraces = true;
        } else {
          this.showComponents = true;
          this.showSilkscreen = true;
          this.showTraces = true;
        }
        if (typeof this.scheduleViewportSync === "function") {
          this.scheduleViewportSync();
        }
      },

      setBoxStatus(status) {
        if (this.isAnalyzing) return;
        var comp = this.activeComponent;
        if (!comp || !this.canEdit) return;
        comp.status = status;
        this.scheduleAutoSave();
      },

      focusNormalizedRegion(xmin, ymin, xmax, ymax) {
        if (this.stageViewMode !== "overview") {
          this.setStageViewMode("overview");
        }
        window.dispatchEvent(
          new CustomEvent("beaker-stage-focus-box", {
            detail: {
              box: {
                idx: this.selectedCompIdx || 0,
                xmin: xmin,
                ymin: ymin,
                xmax: xmax,
                ymax: ymax,
              },
              toggle: false,
            },
          })
        );
      },

      selectComponent(idx, shouldZoom) {
        if (this.isAnalyzing || idx < 0 || idx >= this.components.length) return;
        this.fullImageSelected = false;
        this.selectedCompIdx = idx;
        this.selectedSilkIdx = null;
        this.rightTab = "components";
        var comp = this.components[idx];
        if (this.stageViewMode === "loupe") {
          this.$nextTick(() => this.renderLoupeCanvas());
        } else if (comp && comp.bbox && shouldZoom) {
          this.focusNormalizedRegion(
            comp.bbox.xmin,
            comp.bbox.ymin,
            comp.bbox.xmax,
            comp.bbox.ymax
          );
        }
      },

      cyclePillGroup() {
        if (this.isAnalyzing) return;
        var cur = PILL_GROUPS.indexOf(this.pillGroupMode);
        this.pillGroupMode = PILL_GROUPS[(cur + 1) % PILL_GROUPS.length];
      },

      stepActivePart(delta) {
        if (this.isAnalyzing) return;
        if (this.pillGroupMode === "silk" && this.silkscreenMarkers.length > 0) {
          var curS = this.selectedSilkIdx === null ? 0 : this.selectedSilkIdx;
          var nextS = (curS + delta + this.silkscreenMarkers.length) % this.silkscreenMarkers.length;
          this.jumpToSilkscreen(nextS);
          return;
        }
        if (this.components.length === 0) return;
        var cur = this.selectedCompIdx === null ? 0 : this.selectedCompIdx;
        var next = (cur + delta + this.components.length) % this.components.length;
        this.selectComponent(next, this.isZoomedIn || this.stageViewMode === "loupe");
      },

      jumpToSilkscreen(idx) {
        if (this.isAnalyzing || idx < 0 || idx >= this.silkscreenMarkers.length) return;
        this.fullImageSelected = false;
        this.selectedSilkIdx = idx;
        var m = this.silkscreenMarkers[idx];
        this.focusNormalizedRegion(m.xmin, m.ymin, m.xmax, m.ymax);
      },

      isTypingTarget(el) {
        if (typeof window.beakerIsTypingElement === "function") {
          return window.beakerIsTypingElement(el);
        }
        if (!el || !el.tagName) return false;
        var tag = el.tagName.toLowerCase();
        return (
          tag === "input" ||
          tag === "textarea" ||
          tag === "select" ||
          Boolean(el.isContentEditable)
        );
      },

      isTypingFocused(evt) {
        var active = typeof document !== "undefined" ? document.activeElement : null;
        return this.isTypingTarget(active) || Boolean(evt && evt.target && this.isTypingTarget(evt.target));
      },

      onWindowKeydown(evt) {
        if (!this.hasActiveBoard || this.isAnalyzing) return;
        var isTyping = this.isTypingFocused(evt);
        if (evt.code === "Escape" || evt.key === "Escape") {
          if (window.BeakerShortcuts && window.BeakerShortcuts.isOpen()) {
            evt.preventDefault();
            window.BeakerShortcuts.close();
            return;
          }
          if (this.drawBoxMode) {
            evt.preventDefault();
            this.drawBoxMode = false;
            return;
          }
          if (this.drawTraceMode) {
            evt.preventDefault();
            this.cancelTraceDraw();
            return;
          }
          if (this.pinSilkscreenMode) {
            evt.preventDefault();
            this.pinSilkscreenMode = false;
            return;
          }
          if (this.$refs && this.$refs.pcbFpDialog && this.$refs.pcbFpDialog.open) {
            evt.preventDefault();
            this.closeFootprintCatalog();
            return;
          }
          if (isTyping) {
            if (document.activeElement && typeof document.activeElement.blur === "function") {
              document.activeElement.blur();
            }
            return;
          }
          if (this.stageViewMode === "loupe") {
            evt.preventDefault();
            this.setStageViewMode("overview");
            return;
          }
          if (!this.fullImageSelected && (this.selectedCompIdx !== null || this.selectedSilkIdx !== null)) {
            evt.preventDefault();
            this.selectFullBoardOverview();
          }
          return;
        }
        if (this.$refs && this.$refs.pcbFpDialog && this.$refs.pcbFpDialog.open) return;
        if (isTyping) return;
        if ((evt.metaKey || evt.ctrlKey) && !evt.shiftKey && evt.key.toLowerCase() === "z") {
          if (this.undoDeleteBox()) {
            evt.preventDefault();
          }
          return;
        }
        if ((evt.metaKey || evt.ctrlKey) && evt.key.toLowerCase() === "s") {
          evt.preventDefault();
          if (this.canEdit && typeof this.saveAnalysis === "function") {
            this.saveAnalysis();
          }
          return;
        }
        if (evt.metaKey || evt.ctrlKey) return;
        if (evt.key === "Delete" || evt.key === "Backspace") {
          if (
            this.canEdit &&
            !this.fullImageSelected &&
            this.selectedSilkIdx === null &&
            this.selectedCompIdx !== null &&
            this.selectedCompIdx >= 0 &&
            this.selectedCompIdx < this.components.length &&
            !this.drawBoxMode &&
            !this.drawTraceMode &&
            !this.pinSilkscreenMode
          ) {
            evt.preventDefault();
            this.deleteBox(this.selectedCompIdx);
          }
          return;
        }
        if (evt.key === "?" && window.BeakerShortcuts) {
          evt.preventDefault();
          window.BeakerShortcuts.toggle("pcb");
          return;
        }
        if ((evt.shiftKey && evt.key === "ArrowLeft") || evt.key === "[") {
          evt.preventDefault();
          this.stepActivePart(-1);
          return;
        }
        if ((evt.shiftKey && evt.key === "ArrowRight") || evt.key === "]") {
          evt.preventDefault();
          this.stepActivePart(1);
          return;
        }
        var k = evt.key.toLowerCase();
        if (evt.code === "Space" || evt.key === " ") {
          if (evt.target && evt.target.tagName && evt.target.tagName.toLowerCase() !== "button") {
            evt.preventDefault();
          }
          this.spacePressed = true;
        } else if (evt.key === "ArrowLeft") {
          evt.preventDefault();
          this.stepActivePart(-1);
        } else if (evt.key === "ArrowRight") {
          evt.preventDefault();
          this.stepActivePart(1);
        } else if (evt.key === "+" || evt.key === "=") {
          evt.preventDefault();
          this.stepStageZoom(1);
        } else if (evt.key === "-") {
          evt.preventDefault();
          this.stepStageZoom(-1);
        } else if (k === "0" || k === "f") {
          evt.preventDefault();
          this.resetStageZoom();
        } else if (k === "n") {
          if (this.canEdit) {
            evt.preventDefault();
            this.toggleDrawBoxMode();
          }
        } else if (k === "m") {
          evt.preventDefault();
          this.toggleStageViewMode();
        } else if (k === "r") {
          evt.preventDefault();
          this.rotateStage();
        } else if (k === "c") {
          evt.preventDefault();
          this.toggleContrast();
        } else if (k === "l") {
          evt.preventDefault();
          this.cycleOverlayLayers();
        } else if (k === "t") {
          if (this.canEdit) {
            evt.preventDefault();
            if (this.drawTraceMode) this.cancelTraceDraw();
            else this.startTraceDraw();
          }
        } else if (k === "s") {
          if (this.selectedCompIdx !== null && this.activeComponent && !this.actionBusy) {
            evt.preventDefault();
            this.addComponentToInventory(this.selectedCompIdx);
          }
        } else if (k === "a") {
          evt.preventDefault();
          if (this.stageViewMode === "overview" && (this.isZoomedIn || !this.fullImageSelected)) {
            this.analyzeZoomRegion();
          } else {
            this.analyzeBoard();
          }
        }
      },

      onWindowKeyup(evt) {
        if (!evt || evt.code === "Space" || evt.key === " ") {
          this.spacePressed = false;
        }
      },

      // ------------------------------------------------------------------
      // Manual Trace / Net Overlay Drawing & Custom Silkscreen Pinning
      // ------------------------------------------------------------------
      startTraceDraw() {
        if (this.isAnalyzing) return;
        this.setStageViewMode("overview");
        this.drawBoxMode = false;
        this.pinSilkscreenMode = false;
        this.showTraces = true;
        this.drawTraceMode = true;
        var nextIdx = this.traceOverlays.length + 1;
        this.draftTrace = {
          net_label: "NET_" + nextIdx,
          color: TRACE_PALETTE[(nextIdx - 1) % TRACE_PALETTE.length].hex,
          notes: "",
          nextPinLabel: "",
          points: [],
        };
      },

      onCanvasOverlayClick(evt, stageEl) {
        if (this.spacePressed) return;
        var el =
          stageEl ||
          (this.$el ? this.$el.querySelector(".pcb-stage-frame .photo-bbox-stage") : null);
        if (!el) return;
        var rect = el.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        var api = window.BeakerStudioCanvas;
        var pt =
          api && typeof api.clientPointToStageNormalized === "function"
            ? api.clientPointToStageNormalized(evt.clientX, evt.clientY, rect, this.rotationDeg)
            : {
                x: clamp((evt.clientX - rect.left) / rect.width, 0, 1),
                y: clamp((evt.clientY - rect.top) / rect.height, 0, 1),
              };
        if (!pt) return;

        if (this.drawTraceMode) {
          var pinLbl = (this.draftTrace.nextPinLabel || "").trim();
          this.draftTrace.points.push({
            x: Number(pt.x.toFixed(4)),
            y: Number(pt.y.toFixed(4)),
            pin_label: pinLbl || "P" + (this.draftTrace.points.length + 1),
          });
          this.draftTrace.nextPinLabel = "";
          return;
        }

        if (this.pinSilkscreenMode) {
          var lbl = (this.newSilkLabel || "TP").trim() || "TP";
          var marker = {
            id: "silk-custom-" + Date.now(),
            label: lbl,
            kind: this.newSilkKind || "test_point",
            xmin: clamp(pt.x - 0.04, 0, 0.96),
            ymin: clamp(pt.y - 0.025, 0, 0.96),
            xmax: clamp(pt.x + 0.04, 0.04, 1),
            ymax: clamp(pt.y + 0.025, 0.04, 1),
            x: Number(pt.x.toFixed(4)),
            y: Number(pt.y.toFixed(4)),
            notes: "",
          };
          this.silkscreenMarkers.push(marker);
          this.pinSilkscreenMode = false;
          this.selectedSilkIdx = this.silkscreenMarkers.length - 1;
          this.scheduleAutoSave();
        }
      },

      undoDraftTracePoint() {
        if (this.draftTrace.points.length > 0) {
          this.draftTrace.points.pop();
        }
      },

      cancelTraceDraw() {
        this.drawTraceMode = false;
        this.draftTrace.points = [];
      },

      commitDraftTrace() {
        if (this.draftTrace.points.length < 1) {
          this.errorMsg =
            "Click at least one probe point or two pads on the board to create a trace overlay.";
          return;
        }
        var autoLabel = this.draftTrace.net_label.trim();
        if (!autoLabel || /^NET_\d+$/.test(autoLabel)) {
          var pinChain = this.draftTrace.points
            .map(function (p) {
              return p.pin_label;
            })
            .filter(Boolean);
          if (pinChain.length >= 2) {
            autoLabel = pinChain.join(" -> ");
          }
        }
        this.traceOverlays.push({
          id: "trace-" + Date.now(),
          net_label: autoLabel || "NET_" + (this.traceOverlays.length + 1),
          color: this.draftTrace.color || "#22d3ee",
          points: this.draftTrace.points.slice(),
          notes: (this.draftTrace.notes || "").trim(),
          visible: true,
        });
        this.drawTraceMode = false;
        this.draftTrace.points = [];
        this.scheduleAutoSave();
      },

      tracePolylinePoints(points) {
        if (!Array.isArray(points)) return "";
        return points
          .map(function (p) {
            return (Number(p.x || 0) * 1000).toFixed(1) + "," + (Number(p.y || 0) * 1000).toFixed(1);
          })
          .join(" ");
      },

      sanitizeHexColor(raw, fallback) {
        var s = String(raw || "").trim();
        return /^#[0-9a-fA-F]{3,8}$/.test(s) ? s : fallback || "#22d3ee";
      },

      renderTracesSvgHtml() {
        var html = [];
        var i, j, tr, pts, col, poly;
        for (i = 0; i < this.traceOverlays.length; i++) {
          tr = this.traceOverlays[i];
          if (!tr || tr.visible === false || !Array.isArray(tr.points) || tr.points.length === 0) {
            continue;
          }
          col = this.sanitizeHexColor(tr.color, "#22d3ee");
          poly = this.tracePolylinePoints(tr.points);
          html.push(
            '<polyline points="' +
              poly +
              '" fill="none" stroke="' +
              col +
              '" stroke-width="4" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"></polyline>'
          );
          for (j = 0; j < tr.points.length; j++) {
            pts = tr.points[j];
            html.push(
              '<circle cx="' +
                (Number(pts.x || 0) * 1000).toFixed(1) +
                '" cy="' +
                (Number(pts.y || 0) * 1000).toFixed(1) +
                '" r="8" fill="' +
                col +
                '" stroke="#090d16" stroke-width="2"></circle>'
            );
          }
        }
        if (
          this.drawTraceMode &&
          this.draftTrace &&
          Array.isArray(this.draftTrace.points) &&
          this.draftTrace.points.length > 0
        ) {
          col = this.sanitizeHexColor(this.draftTrace.color, "#22d3ee");
          poly = this.tracePolylinePoints(this.draftTrace.points);
          html.push(
            '<polyline points="' +
              poly +
              '" fill="none" stroke="' +
              col +
              '" stroke-width="4" stroke-dasharray="8 5" vector-effect="non-scaling-stroke"></polyline>'
          );
          for (j = 0; j < this.draftTrace.points.length; j++) {
            pts = this.draftTrace.points[j];
            html.push(
              '<circle cx="' +
                (Number(pts.x || 0) * 1000).toFixed(1) +
                '" cy="' +
                (Number(pts.y || 0) * 1000).toFixed(1) +
                '" r="9" fill="' +
                col +
                '" stroke="#ffffff" stroke-width="2"></circle>'
            );
          }
        }
        return html.join("");
      },

      focusTrace(idx) {
        var tr = this.traceOverlays[idx];
        if (!tr || !Array.isArray(tr.points) || tr.points.length === 0) return;
        tr.visible = true;
        this.showTraces = true;
        var xs = tr.points.map(function (p) {
          return p.x;
        });
        var ys = tr.points.map(function (p) {
          return p.y;
        });
        var xmin = clamp(Math.min.apply(null, xs) - 0.05, 0, 1);
        var ymin = clamp(Math.min.apply(null, ys) - 0.05, 0, 1);
        var xmax = clamp(Math.max.apply(null, xs) + 0.05, 0, 1);
        var ymax = clamp(Math.max.apply(null, ys) + 0.05, 0, 1);
        this.focusNormalizedRegion(xmin, ymin, xmax, ymax);
      },

      removeTrace(idx) {
        this.traceOverlays.splice(idx, 1);
        this.scheduleAutoSave();
      },

      removeSilkscreenMarker(idx) {
        this.silkscreenMarkers.splice(idx, 1);
        if (this.selectedSilkIdx === idx) this.selectedSilkIdx = null;
        this.scheduleAutoSave();
      },

      // ------------------------------------------------------------------
      // Stock Actions: Item Drawer, Pick-by-Light, Inventory, BOM, CSV
      // ------------------------------------------------------------------
      openItemDrawer(itemId) {
        if (!itemId) return;
        if (window.htmx) {
          var drawerBody = document.getElementById("item-drawer-body");
          if (drawerBody) {
            window.htmx.ajax("GET", "/items/" + itemId + "/drawer", {
              target: "#item-drawer-body",
              swap: "innerHTML",
            });
            window.dispatchEvent(new CustomEvent("open-item-drawer"));
            return;
          }
        }
        window.location.href = "/items/" + itemId;
      },

      async triggerPickByLight(locationId, compId) {
        if (!locationId) return;
        this.pblFeedback[compId] = "Lighting…";
        try {
          var resp = await fetch("/hardware/locations/" + locationId + "/illuminate", {
            method: "POST",
          });
          var data = await resp.json();
          var first = data && Array.isArray(data.results) ? data.results[0] : null;
          if (resp.ok && first && first.ok) {
            this.pblFeedback[compId] = "LED On";
          } else {
            this.pblFeedback[compId] = (first && first.message) || "Not configured";
          }
        } catch (_err) {
          this.pblFeedback[compId] = "Error";
        }
      },

      // Sprint 3C (#31): DatasheetProvider chain (DigiKey/Mouser/LCSC -> Alldatasheet) + local PDF cache.
      async datasheetAction(comp, action) {
        if (!comp || !comp.stock || !comp.stock.item_id) return;
        this.dsBusy[comp.id] = true;
        this.dsFeedback[comp.id] = "";
        try {
          var resp = await fetch("/api/v1/items/" + comp.stock.item_id + "/datasheet/" + action, { method: "POST" });
          var data = await resp.json();
          if (data.datasheet_url) comp.stock.datasheet_url = data.datasheet_url;
          if (data.offline && data.datasheet_local) comp.stock.datasheet_local = data.datasheet_local;
          comp.stock.datasheet_lang = data.datasheet_lang || null;
          this.dsLinks[comp.id] = data.ok ? "" : (data.fallback_url || "");
          this.dsFeedback[comp.id] = data.cache_error || (resp.ok ? (data.ok ? "" : "Not found at distributors") : (data.detail || "Error"));
        } catch (_err) {
          this.dsFeedback[comp.id] = "Error";
        } finally {
          this.dsBusy[comp.id] = false;
        }
      },

      async datasheetLookup(comp) {
        if (!comp) return;
        var q = String(comp.mpn || comp.part_name || comp.value || "").trim();
        if (!q) return;
        this.dsBusy[comp.id] = true;
        this.dsFeedback[comp.id] = "";
        try {
          var resp = await fetch("/api/v1/datasheets/lookup?mpn=" + encodeURIComponent(q));
          var data = await resp.json();
          this.dsLinks[comp.id] = data.url || data.fallback_url || "";
          if (!data.url) this.dsFeedback[comp.id] = "Not found at distributors";
        } catch (_err) {
          this.dsFeedback[comp.id] = "Error";
        } finally {
          this.dsBusy[comp.id] = false;
        }
      },

      async addComponentToInventory(idx) {
        if (this.isAnalyzing) return;
        var comp = this.components[idx];
        if (!comp || !this.canCreateItem) return;
        this.actionBusy = true;
        this.errorMsg = "";
        try {
          var payload = {
            analysis_id: this.analysisId,
            component_id: comp.id,
            part_name: comp.part_name,
            mpn: comp.mpn || null,
            package: comp.package || null,
            value: comp.value || null,
            role: comp.role || null,
            ocr_text: comp.ocr_text || null,
            image_path: this.imagePath || null,
            bbox: comp.bbox || null,
            quantity: 1,
            storage_location_id: this.targetInventoryLocId
              ? parseInt(this.targetInventoryLocId, 10)
              : null,
          };
          var resp = await fetch("/api/pcb-inspector/add-to-inventory", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Could not add component to inventory.";
            return;
          }
          comp.matched_item_id = data.item.id;
          comp.in_stock = Boolean(data.stock && data.stock.total_quantity > 0);
          comp.stock = data.stock;
          this.statusMsg = "Added '" + data.item.name + "' (" + data.item.code + ") to inventory.";
          this.scheduleAutoSave();
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        } finally {
          this.actionBusy = false;
        }
      },

      async addComponentToBom(idx) {
        if (this.isAnalyzing) return;
        var comp = this.components[idx];
        var projId = this.targetBomProjectId || this.projectId;
        if (!comp || !projId) {
          this.errorMsg = "Select a target project first.";
          return;
        }
        this.actionBusy = true;
        this.errorMsg = "";
        try {
          var payload = {
            project_id: parseInt(String(projId), 10),
            item_id:
              comp.stock && comp.stock.item_id ? comp.stock.item_id : comp.matched_item_id || null,
            create_if_missing: true,
            part_name: comp.part_name,
            mpn: comp.mpn || null,
            package: comp.package || null,
            value: comp.value || null,
            designator: comp.designator || "",
            required_quantity: 1,
          };
          var resp = await fetch("/api/pcb-inspector/add-to-bom", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Could not add component to project BOM.";
            return;
          }
          comp.matched_item_id = data.item_id;
          this.statusMsg =
            "Added " +
            (comp.designator ? comp.designator + " (" + comp.part_name + ")" : comp.part_name) +
            " to project '" +
            data.project_name +
            "' BOM.";
          this.scheduleAutoSave();
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        } finally {
          this.actionBusy = false;
        }
      },

      async exportBomCsv() {
        if (this.isAnalyzing) return;
        try {
          var resp = await fetch("/api/pcb-inspector/export-csv", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              title: this.boardTitle || "pcb_analysis",
              board_revision: this.boardRevision || null,
              components: this.components,
            }),
          });
          if (!resp.ok) return;
          var blob = await resp.blob();
          var url = URL.createObjectURL(blob);
          var a = document.createElement("a");
          a.href = url;
          a.download =
            ((this.boardTitle || "pcb_analysis").toLowerCase().replace(/[^a-z0-9]+/g, "_") || "pcb") +
            "_bom.csv";
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
          URL.revokeObjectURL(url);
        } catch (_e) {}
      },
    };

    // Merge shared Studio Loupe & Zoom Mixin while preserving all reactive getters on baseObj
    var merged = Object.assign({}, loupeMixin);
    Object.defineProperties(merged, Object.getOwnPropertyDescriptors(baseObj));
    return merged;
  }

  window.pcbInspectorWorkspace = createPcbInspectorWorkspace;
  document.addEventListener("alpine:init", function () {
    if (window.Alpine) {
      window.Alpine.data("pcbInspectorWorkspace", createPcbInspectorWorkspace);
    }
  });
})();
