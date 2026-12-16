/* =========================================================================
   BEAKER — PCB Inspector Studio Controller
   "Google Maps for PCBs" free pan & cursor-anchored 800% zoom,
   ROI zoom-region re-analysis, box diagnostic measurements, and auto-persistence.
   ========================================================================= */
(function () {
  "use strict";

  var TRACE_PALETTE = [
    { hex: "#22d3ee", name: "Cyan" },
    { hex: "#10b981", name: "Emerald" },
    { hex: "#f59e0b", name: "Amber" },
    { hex: "#f43f5e", name: "Rose" },
    { hex: "#a855f7", name: "Violet" },
  ];

  var PILL_GROUPS = ["all", "parts", "testpoints", "silk"];

  function clamp(val, min, max) {
    return Math.max(min, Math.min(max, val));
  }

  function createPcbInspectorWorkspace() {
    return {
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
      savedListOpen: false,
      studioSavedOpen: false,
      pillGroupMode: "all",

      // "Google Maps for PCBs" Stage Viewport State (Unclipped up to 800%)
      viewMode: "overview",
      boardNaturalW: 960,
      boardNaturalH: 640,
      boardBaseW: 720,
      boardBaseH: 480,
      fitScale: 1.0,
      zoomScale: 1.0,
      panX: 0,
      panY: 0,
      rotationDeg: 0,
      highContrast: false,
      isAnimatingZoom: false,
      zoomAnimTimer: null,
      pendingRestoredViewport: null,

      // Pointer, Touch, Space+Drag & Box Manipulation State
      spacePressed: false,
      isPanning: false,
      panStartX: 0,
      panStartY: 0,
      panOriginX: 0,
      panOriginY: 0,
      pointerMoved: false,
      touchPinchDist: 0,
      touchPinchScale: 1,
      touchPinchMidX: 0,
      touchPinchMidY: 0,
      drawBoxMode: false,
      draftBoxStart: null,
      draftBoxRect: null,
      boxDragState: null,

      // Overlay layer switches & Spotlight
      showComponents: true,
      showSilkscreen: true,
      showTraces: true,
      hoveredSpotlight: null,
      pinnedSpotlight: null,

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
          this.recomputeStageMetrics(false);
          if (this.pendingRestoredViewport) {
            this.applyViewportSnapshot(this.pendingRestoredViewport);
            this.pendingRestoredViewport = null;
          }
          this.renderMiniCrop();
        });

        this.$watch("viewMode", (mode) => {
          if (mode === "loupe") {
            this.$nextTick(() => this.renderLoupeCanvas());
          } else {
            this.$nextTick(() => this.recomputeStageMetrics(false));
          }
          this.scheduleViewportSync();
        });
        this.$watch("selectedCompIdx", () => {
          this.$nextTick(() => {
            this.renderMiniCrop();
            if (this.viewMode === "loupe") this.renderLoupeCanvas();
          });
          this.scheduleViewportSync();
        });
        this.$watch("rotationDeg", () => {
          this.$nextTick(() => {
            this.renderMiniCrop();
            if (this.viewMode === "loupe") this.renderLoupeCanvas();
          });
        });
        this.$watch("highContrast", () => {
          this.$nextTick(() => {
            if (this.viewMode === "loupe") this.renderLoupeCanvas();
          });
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
        var stepText =
          this.analysisMode === "region"
            ? this.t("analyzing_region_step", "Analyzing zoom region…")
            : this.t("analyzing_board_step", "Vision-LLM analyzing PCB…");
        return stepText + " (" + String(this.elapsedSeconds || 0) + "s)";
      },

      get headerStatusLabel() {
        if (this.isAnalyzing) {
          return this.t("status_analyzing", "Analyzing…") + " (" + String(this.elapsedSeconds || 0) + "s)";
        }
        if (this.autoSaveState === "saving" || this.saving) {
          return this.t("autosave_saving", "Saving…");
        }
        return this.t("autosave_saved", "Draft saved");
      },

      get hasActiveBoard() {
        return Boolean(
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

      get minZoom() {
        return Math.min(0.35, this.fitScale * 0.5);
      },

      get maxZoom() {
        return Math.max(8.0, this.fitScale * 8.0);
      },

      get displayZoomPercent() {
        var base = Math.max(0.05, this.fitScale || 1.0);
        return Math.max(10, Math.min(800, Math.round((this.zoomScale / base) * 100)));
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

      get activeSpotlight() {
        return this.hoveredSpotlight || this.pinnedSpotlight;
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
            var isTp = c.box_kind === "test_point" || /^TP/i.test(c.designator || "");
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
              active: this.selectedCompIdx === i && this.selectedSilkIdx === null,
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
              active: this.selectedSilkIdx === i,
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
        if (/^(GND|AGND|DGND|PGND)$/i.test(ocr) || (blob.indexOf("gnd") !== -1 && (cls === "test_point" || prefix === "TP" || blob.indexOf("pad") !== -1))) {
          return "GND Pad";
        }
        if (cls === "test_point" || prefix === "TP" || blob.indexOf("testpad") !== -1 || blob.indexOf("test point") !== -1 || blob.indexOf("probe") !== -1) {
          return "TP" + (idx + 1);
        }
        if (prefix === "LED" || blob.indexOf("led") !== -1) return "LED";
        if (prefix === "F" || blob.indexOf("fuse") !== -1 || blob.indexOf("ptc") !== -1) return "SMD Fuse";
        if (prefix === "C" || blob.indexOf("cap") !== -1 || blob.indexOf("mlcc") !== -1) return "SMD Cap";
        if (prefix === "R" || blob.indexOf("resistor") !== -1) return "SMD Res";
        if (prefix === "D" || blob.indexOf("diode") !== -1) return "SMD Diode";
        if (prefix === "L" || prefix === "FB" || blob.indexOf("inductor") !== -1 || blob.indexOf("ferrite") !== -1) return "Inductor";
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
        var suffix = st === "ok" ? " [OK]" : st === "warning" ? " [WARN]" : st === "fault" ? " [FAULT]" : "";
        return parts.join(" · ") + suffix;
      },

      boxPositionStyle(comp) {
        var b = (comp && comp.bbox) || { xmin: 0.1, ymin: 0.1, xmax: 0.2, ymax: 0.2 };
        var left = (b.xmin * 100).toFixed(3);
        var top = (b.ymin * 100).toFixed(3);
        var width = (Math.max(0.004, b.xmax - b.xmin) * 100).toFixed(3);
        var height = (Math.max(0.004, b.ymax - b.ymin) * 100).toFixed(3);
        return "left:" + left + "%; top:" + top + "%; width:" + width + "%; height:" + height + "%;";
      },

      // ------------------------------------------------------------------
      // LocalStorage + Server Session Persistence & Auto-Save
      // ------------------------------------------------------------------
      localDraftKey() {
        return "beaker.pcb_inspector.draft." + String(this.userId || 1);
      },

      buildViewportSnapshot() {
        var bw = Math.max(1, this.boardBaseW || 720);
        var bh = Math.max(1, this.boardBaseH || 480);
        return {
          zoomRatio: Number((this.zoomScale / Math.max(0.05, this.fitScale || 1)).toFixed(4)),
          panRatioX: Number((this.panX / bw).toFixed(4)),
          panRatioY: Number((this.panY / bh).toFixed(4)),
          rotationDeg: this.rotationDeg % 360,
          highContrast: Boolean(this.highContrast),
          viewMode: this.viewMode,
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
        }
        if (typeof vp.highContrast === "boolean") this.highContrast = vp.highContrast;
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
        this.recomputeStageMetrics(false);
        var zRatio = Number(vp.zoomRatio);
        if (zRatio > 0.1) {
          this.zoomScale = clamp(this.fitScale * zRatio, this.minZoom, this.maxZoom);
        }
        if (typeof vp.panRatioX === "number") {
          this.panX = vp.panRatioX * (this.boardBaseW || 720);
        }
        if (typeof vp.panRatioY === "number") {
          this.panY = vp.panRatioY * (this.boardBaseH || 480);
        }
        if (vp.viewMode === "loupe" && this.activeComponent) {
          this.viewMode = "loupe";
        } else {
          this.viewMode = "overview";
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
              project_id: snap.projectId ? parseInt(snap.projectId, 10) : null,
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
          this.pinnedSpotlight = null;
          this.autoSaveState = "saved";
          this.autoSaveDirty = false;

          // Prefer newer local viewport if matching analysisId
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
            this.fitToViewport(false);
          }
        } finally {
          this.hydrating = false;
        }
        this.writeLocalSnapshot();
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
          this.$nextTick(() => this.recomputeStageMetrics(true));
        }
        this.showFeedback("warning", this.t("analysis_cancelled_msg", "Vision-LLM analysis cancelled."), 6000);
      },

      async startNewSession() {
        if (this.isAnalyzing) {
          if (this.analysisAbortController) {
            try {
              this.analysisAbortController.abort();
            } catch (_e) {}
          }
          this.endAnalysisState();
        }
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
        this.pinnedSpotlight = null;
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
          this.$nextTick(() => {
            this.recomputeStageMetrics(true);
            this.renderMiniCrop();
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
      // Targeted Zoom-Region Re-Analysis (POST /tools/pcb-inspector/analyze-region)
      // ------------------------------------------------------------------
      computeVisibleRoi() {
        var vpEl = this.$refs.pcbViewportEl;
        var vw = vpEl && vpEl.clientWidth ? vpEl.clientWidth : 720;
        var vh = vpEl && vpEl.clientHeight ? vpEl.clientHeight : 480;
        var bw = Math.max(1, this.boardBaseW || 720);
        var bh = Math.max(1, this.boardBaseH || 480);
        var z = Math.max(0.1, this.zoomScale || 1.0);
        var rot = ((this.rotationDeg % 360) + 360) % 360;

        var corners = [
          [0, 0],
          [vw, 0],
          [vw, vh],
          [0, vh],
        ];
        var xs = [];
        var ys = [];
        for (var i = 0; i < corners.length; i++) {
          var rx = (corners[i][0] - vw * 0.5 - this.panX) / z;
          var ry = (corners[i][1] - vh * 0.5 - this.panY) / z;
          var lx = rx;
          var ly = ry;
          if (rot === 90) {
            lx = ry;
            ly = -rx;
          } else if (rot === 180) {
            lx = -rx;
            ly = -ry;
          } else if (rot === 270) {
            lx = -ry;
            ly = rx;
          }
          xs.push(0.5 + lx / bw);
          ys.push(0.5 + ly / bh);
        }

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

      computeBoxIou(a, b) {
        if (!a || !b) return 0;
        var ix0 = Math.max(Number(a.xmin) || 0, Number(b.xmin) || 0);
        var iy0 = Math.max(Number(a.ymin) || 0, Number(b.ymin) || 0);
        var ix1 = Math.min(Number(a.xmax) || 0, Number(b.xmax) || 0);
        var iy1 = Math.min(Number(a.ymax) || 0, Number(b.ymax) || 0);
        var iw = Math.max(0, ix1 - ix0);
        var ih = Math.max(0, iy1 - iy0);
        var inter = iw * ih;
        if (inter <= 0) return 0;
        var areaA = Math.max(1e-6, ((Number(a.xmax) || 0) - (Number(a.xmin) || 0)) * ((Number(a.ymax) || 0) - (Number(a.ymin) || 0)));
        var areaB = Math.max(1e-6, ((Number(b.xmax) || 0) - (Number(b.xmin) || 0)) * ((Number(b.ymax) || 0) - (Number(b.ymin) || 0)));
        return inter / Math.max(1e-6, areaA + areaB - inter);
      },

      deduplicateClientComponents(list) {
        var out = [];
        for (var i = 0; i < list.length; i++) {
          var cand = list[i];
          var dup = false;
          for (var j = 0; j < out.length; j++) {
            if (this.computeBoxIou(cand.bbox, out[j].bbox) > 0.45) {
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
          this.$nextTick(() => this.renderMiniCrop());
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
          var isFirstCreate = !this.analysisId && data.analysis && data.analysis.id;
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
          this.$nextTick(() => {
            this.recomputeStageMetrics(true);
            this.renderMiniCrop();
          });
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        }
      },

      async deleteSavedAnalysis(id) {
        if (!window.confirm("Delete saved PCB analysis #" + id + "?")) return;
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
      // "Google Maps for PCBs" Unclipped Stage Geometry, Pan & 800% Zoom
      // ------------------------------------------------------------------
      onBoardImageLoaded() {
        var img = this.$refs.boardImg;
        if (img && img.naturalWidth && img.naturalHeight) {
          this.boardNaturalW = img.naturalWidth;
          this.boardNaturalH = img.naturalHeight;
          this.recomputeStageMetrics(!this.pendingRestoredViewport && this.panX === 0 && this.panY === 0);
          if (this.pendingRestoredViewport) {
            this.applyViewportSnapshot(this.pendingRestoredViewport);
            this.pendingRestoredViewport = null;
          }
          this.renderMiniCrop();
          if (this.viewMode === "loupe") this.renderLoupeCanvas();
        }
      },

      onWindowResize() {
        if (!this.hasActiveBoard) return;
        this.recomputeStageMetrics(false);
      },

      recomputeStageMetrics(resetToFit) {
        var vpEl = this.$refs.pcbViewportEl;
        var vw = vpEl && vpEl.clientWidth > 60 ? vpEl.clientWidth : 780;
        var vh = vpEl && vpEl.clientHeight > 60 ? vpEl.clientHeight : 500;
        var pad = 28;
        var availW = Math.max(120, vw - pad);
        var availH = Math.max(120, vh - pad);

        var nw = Math.max(100, this.boardNaturalW || 960);
        var nh = Math.max(100, this.boardNaturalH || 640);
        var baseFit = Math.min(availW / nw, availH / nh);
        this.boardBaseW = Math.max(120, Math.round(nw * baseFit));
        this.boardBaseH = Math.max(100, Math.round(nh * baseFit));

        var rot = ((this.rotationDeg % 360) + 360) % 360;
        if (rot === 90 || rot === 270) {
          this.fitScale = Math.min(availW / this.boardBaseH, availH / this.boardBaseW);
        } else {
          this.fitScale = 1.0;
        }

        if (resetToFit) {
          this.zoomScale = this.fitScale;
          this.panX = 0;
          this.panY = 0;
        } else {
          this.zoomScale = clamp(this.zoomScale, this.minZoom, this.maxZoom);
        }
      },

      stageTransformStyle() {
        var w = Math.max(120, this.boardBaseW || 720);
        var h = Math.max(100, this.boardBaseH || 480);
        var parts = [
          "translate3d(" + this.panX.toFixed(1) + "px, " + this.panY.toFixed(1) + "px, 0)",
          "scale(" + this.zoomScale.toFixed(4) + ")",
        ];
        if (this.rotationDeg % 360 !== 0) {
          parts.push("rotate(" + (this.rotationDeg % 360) + "deg)");
        }
        return (
          "width:" +
          w +
          "px; height:" +
          h +
          "px; margin-left:" +
          (-w / 2).toFixed(1) +
          "px; margin-top:" +
          (-h / 2).toFixed(1) +
          "px; transform:" +
          parts.join(" ") +
          "; --bbox-zoom:" +
          this.zoomScale.toFixed(3) +
          ";"
        );
      },

      stageImageFilterStyle() {
        if (!this.highContrast) return "";
        return "filter: contrast(1.38) brightness(1.06) saturate(1.14);";
      },

      triggerZoomAnimation() {
        this.isAnimatingZoom = true;
        if (this.zoomAnimTimer) clearTimeout(this.zoomAnimTimer);
        var self = this;
        this.zoomAnimTimer = setTimeout(function () {
          self.isAnimatingZoom = false;
        }, 180);
      },

      zoomAboutPoint(targetScale, pxInVp, pyInVp, animate) {
        var vpEl = this.$refs.pcbViewportEl;
        var vw = vpEl && vpEl.clientWidth ? vpEl.clientWidth : 780;
        var vh = vpEl && vpEl.clientHeight ? vpEl.clientHeight : 500;
        var oldScale = Math.max(0.05, this.zoomScale || 1.0);
        var nextScale = clamp(targetScale, this.minZoom, this.maxZoom);
        var relX = pxInVp - vw * 0.5;
        var relY = pyInVp - vh * 0.5;

        var nextPanX = relX - ((relX - this.panX) / oldScale) * nextScale;
        var nextPanY = relY - ((relY - this.panY) / oldScale) * nextScale;

        if (animate) this.triggerZoomAnimation();
        this.zoomScale = nextScale;
        this.panX = nextPanX;
        this.panY = nextPanY;
        this.scheduleViewportSync();
      },

      onWheelZoom(evt) {
        if (this.viewMode !== "overview") return;
        var vpEl = this.$refs.pcbViewportEl;
        if (!vpEl) return;
        var rect = vpEl.getBoundingClientRect();
        var mx = evt.clientX - rect.left;
        var my = evt.clientY - rect.top;
        var dy = clamp(evt.deltaY, -180, 180);
        var factor = Math.exp(-dy * 0.0024);
        this.zoomAboutPoint(this.zoomScale * factor, mx, my, false);
      },

      stepZoom(dir) {
        var vpEl = this.$refs.pcbViewportEl;
        var vw = vpEl && vpEl.clientWidth ? vpEl.clientWidth : 780;
        var vh = vpEl && vpEl.clientHeight ? vpEl.clientHeight : 500;
        var factor = dir > 0 ? 1.38 : 1 / 1.38;
        this.zoomAboutPoint(this.zoomScale * factor, vw * 0.5, vh * 0.5, true);
      },

      fitToViewport(animate) {
        this.viewMode = "overview";
        this.pinnedSpotlight = null;
        this.recomputeStageMetrics(false);
        if (animate) this.triggerZoomAnimation();
        this.zoomScale = this.fitScale;
        this.panX = 0;
        this.panY = 0;
        this.scheduleViewportSync();
      },

      resetViewport() {
        this.fitToViewport(true);
      },

      rotateStage() {
        this.rotationDeg = (this.rotationDeg + 90) % 360;
        var prevRatio = this.zoomScale / Math.max(0.05, this.fitScale || 1.0);
        this.recomputeStageMetrics(false);
        this.zoomScale = clamp(this.fitScale * prevRatio, this.minZoom, this.maxZoom);
        this.scheduleViewportSync();
      },

      toggleContrast() {
        this.highContrast = !this.highContrast;
        this.scheduleViewportSync();
      },

      // ------------------------------------------------------------------
      // Keyboard Shortcuts (Space+Drag, Esc, Arrow Pager, +/-/0 Zoom)
      // ------------------------------------------------------------------
      isTypingTarget(el) {
        if (!el || !el.tagName) return false;
        var tag = el.tagName.toLowerCase();
        return tag === "input" || tag === "textarea" || tag === "select" || Boolean(el.isContentEditable);
      },

      onWindowKeydown(evt) {
        if (!this.hasActiveBoard) return;
        if (evt.code === "Escape") {
          if (this.drawBoxMode) {
            this.drawBoxMode = false;
            this.draftBoxRect = null;
          }
          if (this.drawTraceMode) this.cancelTraceDraw();
          if (this.pinSilkscreenMode) this.pinSilkscreenMode = false;
          return;
        }
        if (this.isTypingTarget(evt.target)) return;
        if (evt.code === "Space") {
          evt.preventDefault();
          this.spacePressed = true;
        } else if (evt.key === "+" || evt.key === "=") {
          evt.preventDefault();
          this.stepZoom(1);
        } else if (evt.key === "-") {
          evt.preventDefault();
          this.stepZoom(-1);
        } else if (evt.key === "0") {
          evt.preventDefault();
          this.fitToViewport(true);
        }
      },

      onWindowKeyup(evt) {
        if (evt.code === "Space") {
          this.spacePressed = false;
        }
      },

      // ------------------------------------------------------------------
      // Pointer, Touch & Box Move / Resize / Draw Handlers
      // ------------------------------------------------------------------
      clientToNormalizedPoint(clientX, clientY) {
        var vpEl = this.$refs.pcbViewportEl;
        if (!vpEl) return null;
        var rect = vpEl.getBoundingClientRect();
        if (!rect.width || !rect.height) return null;
        var sx = clientX - rect.left;
        var sy = clientY - rect.top;
        var z = Math.max(0.05, this.zoomScale || 1.0);
        var rx = (sx - rect.width * 0.5 - this.panX) / z;
        var ry = (sy - rect.height * 0.5 - this.panY) / z;
        var rot = ((this.rotationDeg % 360) + 360) % 360;
        var lx = rx;
        var ly = ry;
        if (rot === 90) {
          lx = ry;
          ly = -rx;
        } else if (rot === 180) {
          lx = -rx;
          ly = -ry;
        } else if (rot === 270) {
          lx = -ry;
          ly = rx;
        }
        var bw = Math.max(1, this.boardBaseW || 720);
        var bh = Math.max(1, this.boardBaseH || 480);
        return {
          x: Number(clamp(0.5 + lx / bw, 0, 1).toFixed(4)),
          y: Number(clamp(0.5 + ly / bh, 0, 1).toFixed(4)),
        };
      },

      eventToNormalizedPoint(evt) {
        return this.clientToNormalizedPoint(evt.clientX, evt.clientY);
      },

      toggleDrawBoxMode() {
        this.viewMode = "overview";
        this.drawTraceMode = false;
        this.pinSilkscreenMode = false;
        this.drawBoxMode = !this.drawBoxMode;
        this.draftBoxStart = null;
        this.draftBoxRect = null;
      },

      onBoxPointerDown(evt, idx, mode) {
        if (this.spacePressed || this.drawBoxMode || this.drawTraceMode || this.pinSilkscreenMode) {
          return;
        }
        if (evt.button !== undefined && evt.button !== 0) return;
        if (!this.canEdit) return;
        if (mode !== "resize" && this.selectedCompIdx !== idx) {
          // Let background pan work naturally; click without drag will select the box
          return;
        }
        evt.stopPropagation();
        var pt = this.eventToNormalizedPoint(evt);
        var comp = this.components[idx];
        if (!pt || !comp || !comp.bbox) return;
        this.pointerMoved = false;
        this.boxDragState = {
          idx: idx,
          mode: mode,
          startX: pt.x,
          startY: pt.y,
          orig: {
            xmin: comp.bbox.xmin,
            ymin: comp.bbox.ymin,
            xmax: comp.bbox.xmax,
            ymax: comp.bbox.ymax,
          },
        };
      },

      onStagePointerDown(evt) {
        if (this.viewMode !== "overview") return;
        if (evt.pointerType === "touch") return;
        if (evt.button !== undefined && evt.button !== 0 && evt.button !== 1) return;

        if (this.drawBoxMode && !this.spacePressed) {
          var pt = this.eventToNormalizedPoint(evt);
          if (!pt) return;
          this.draftBoxStart = pt;
          this.draftBoxRect = { xmin: pt.x, ymin: pt.y, xmax: pt.x, ymax: pt.y };
          return;
        }

        if ((this.drawTraceMode || this.pinSilkscreenMode) && !this.spacePressed) {
          return;
        }

        this.isPanning = true;
        this.pointerMoved = false;
        this.panStartX = evt.clientX;
        this.panStartY = evt.clientY;
        this.panOriginX = this.panX;
        this.panOriginY = this.panY;
      },

      onStagePointerMove(evt) {
        if (evt.pointerType === "touch") return;

        if (this.boxDragState) {
          var pt = this.eventToNormalizedPoint(evt);
          if (!pt) return;
          var dxN = pt.x - this.boxDragState.startX;
          var dyN = pt.y - this.boxDragState.startY;
          if (Math.abs(dxN) > 0.002 || Math.abs(dyN) > 0.002) {
            this.pointerMoved = true;
          }
          var comp = this.components[this.boxDragState.idx];
          if (!comp) return;
          var orig = this.boxDragState.orig;
          if (this.boxDragState.mode === "move") {
            var w = orig.xmax - orig.xmin;
            var h = orig.ymax - orig.ymin;
            var nx0 = clamp(orig.xmin + dxN, 0, 1 - w);
            var ny0 = clamp(orig.ymin + dyN, 0, 1 - h);
            comp.bbox = {
              xmin: Number(nx0.toFixed(4)),
              ymin: Number(ny0.toFixed(4)),
              xmax: Number((nx0 + w).toFixed(4)),
              ymax: Number((ny0 + h).toFixed(4)),
            };
          } else {
            comp.bbox = {
              xmin: orig.xmin,
              ymin: orig.ymin,
              xmax: Number(clamp(orig.xmax + dxN, orig.xmin + 0.008, 1).toFixed(4)),
              ymax: Number(clamp(orig.ymax + dyN, orig.ymin + 0.008, 1).toFixed(4)),
            };
          }
          return;
        }

        if (this.drawBoxMode && this.draftBoxStart) {
          var dpt = this.eventToNormalizedPoint(evt);
          if (!dpt) return;
          this.draftBoxRect = {
            xmin: Math.min(this.draftBoxStart.x, dpt.x),
            ymin: Math.min(this.draftBoxStart.y, dpt.y),
            xmax: Math.max(this.draftBoxStart.x, dpt.x),
            ymax: Math.max(this.draftBoxStart.y, dpt.y),
          };
          return;
        }

        if (!this.isPanning) return;
        var dx = evt.clientX - this.panStartX;
        var dy = evt.clientY - this.panStartY;
        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
          this.pointerMoved = true;
          this.panX = this.panOriginX + dx;
          this.panY = this.panOriginY + dy;
        }
      },

      onStagePointerUp() {
        if (this.boxDragState) {
          var moved = this.pointerMoved;
          this.boxDragState = null;
          if (moved) {
            this.renderMiniCrop();
            this.scheduleAutoSave();
          }
          setTimeout(() => {
            this.pointerMoved = false;
          }, 0);
          return;
        }

        if (this.drawBoxMode && this.draftBoxStart && this.draftBoxRect) {
          var r = this.draftBoxRect;
          this.draftBoxStart = null;
          this.draftBoxRect = null;
          var x0 = clamp(r.xmin, 0, 0.97);
          var y0 = clamp(r.ymin, 0, 0.97);
          var x1 = clamp(Math.max(r.xmax, x0 + 0.025), x0 + 0.008, 1);
          var y1 = clamp(Math.max(r.ymax, y0 + 0.025), y0 + 0.008, 1);
          this.createManualBox(x0, y0, x1, y1);
          this.drawBoxMode = false;
          return;
        }

        if (this.isPanning) {
          this.isPanning = false;
          if (this.pointerMoved) {
            this.scheduleViewportSync();
          }
          setTimeout(() => {
            this.pointerMoved = false;
          }, 0);
        }
      },

      onStageTouchStart(evt) {
        if (this.viewMode !== "overview" || this.drawBoxMode || this.drawTraceMode) return;
        if (evt.touches.length === 1) {
          this.isPanning = true;
          this.pointerMoved = false;
          this.panStartX = evt.touches[0].clientX;
          this.panStartY = evt.touches[0].clientY;
          this.panOriginX = this.panX;
          this.panOriginY = this.panY;
        } else if (evt.touches.length === 2) {
          this.isPanning = false;
          var t0 = evt.touches[0];
          var t1 = evt.touches[1];
          this.touchPinchDist = Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY);
          this.touchPinchScale = this.zoomScale;
          var vpEl = this.$refs.pcbViewportEl;
          var rect = vpEl ? vpEl.getBoundingClientRect() : { left: 0, top: 0 };
          this.touchPinchMidX = (t0.clientX + t1.clientX) * 0.5 - rect.left;
          this.touchPinchMidY = (t0.clientY + t1.clientY) * 0.5 - rect.top;
        }
      },

      onStageTouchMove(evt) {
        if (this.viewMode !== "overview") return;
        if (evt.touches.length === 1 && this.isPanning) {
          evt.preventDefault();
          var dx = evt.touches[0].clientX - this.panStartX;
          var dy = evt.touches[0].clientY - this.panStartY;
          if (Math.abs(dx) > 2 || Math.abs(dy) > 2) {
            this.pointerMoved = true;
            this.panX = this.panOriginX + dx;
            this.panY = this.panOriginY + dy;
          }
        } else if (evt.touches.length === 2 && this.touchPinchDist > 8) {
          evt.preventDefault();
          var t0 = evt.touches[0];
          var t1 = evt.touches[1];
          var dist = Math.hypot(t1.clientX - t0.clientX, t1.clientY - t0.clientY);
          var nextScale = this.touchPinchScale * (dist / this.touchPinchDist);
          this.zoomAboutPoint(nextScale, this.touchPinchMidX, this.touchPinchMidY, false);
        }
      },

      onStageTouchEnd() {
        this.isPanning = false;
        this.touchPinchDist = 0;
        this.scheduleViewportSync();
      },

      createManualBox(xmin, ymin, xmax, ymax) {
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
        this.selectedCompIdx = this.components.length - 1;
        this.selectedSilkIdx = null;
        this.rightTab = "components";
        this.scheduleAutoSave();
        this.$nextTick(() => this.renderMiniCrop());
      },

      deleteBox(idx) {
        if (idx === null || idx < 0 || idx >= this.components.length) return;
        this.components.splice(idx, 1);
        if (this.components.length === 0) {
          this.selectedCompIdx = null;
        } else {
          this.selectedCompIdx = Math.min(idx, this.components.length - 1);
        }
        this.scheduleAutoSave();
      },

      setBoxStatus(status) {
        var comp = this.activeComponent;
        if (!comp || !this.canEdit) return;
        comp.status = status;
        this.scheduleAutoSave();
      },

      applyOcrToActiveBox() {
        var comp = this.activeComponent;
        if (!comp || !comp.ocr_text || !this.canEdit) return;
        var clean = comp.ocr_text.replace(/\s+/g, " ").trim();
        if (!comp.mpn) comp.mpn = clean;
        comp.part_name = clean;
        this.scheduleAutoSave();
      },

      // ------------------------------------------------------------------
      // Spotlight, Focus, Loupe, Mini Crop & Bottom Pill Pager
      // ------------------------------------------------------------------
      setBoxHover(box) {
        if (!box) {
          this.hoveredSpotlight = null;
          return;
        }
        var pad = 0.012;
        var x0 = clamp((box.xmin || 0) - pad, 0, 1);
        var y0 = clamp((box.ymin || 0) - pad, 0, 1);
        var x1 = clamp((box.xmax || 0.2) + pad, 0, 1);
        var y1 = clamp((box.ymax || 0.2) + pad, 0, 1);
        this.hoveredSpotlight = {
          x: Math.round(x0 * 1000),
          y: Math.round(y0 * 1000),
          w: Math.max(20, Math.round((x1 - x0) * 1000)),
          h: Math.max(20, Math.round((y1 - y0) * 1000)),
        };
      },

      focusNormalizedRegion(xmin, ymin, xmax, ymax, targetZoomMult) {
        this.viewMode = "overview";
        this.recomputeStageMetrics(false);
        var cx = (xmin + xmax) * 0.5;
        var cy = (ymin + ymax) * 0.5;
        var mult = targetZoomMult || 2.4;
        var z = clamp(this.fitScale * mult, this.fitScale * 1.35, this.maxZoom);

        var dx = (cx - 0.5) * this.boardBaseW;
        var dy = (cy - 0.5) * this.boardBaseH;
        var rot = ((this.rotationDeg % 360) + 360) % 360;
        var rdx = dx;
        var rdy = dy;
        if (rot === 90) {
          rdx = -dy;
          rdy = dx;
        } else if (rot === 180) {
          rdx = -dx;
          rdy = -dy;
        } else if (rot === 270) {
          rdx = dy;
          rdy = -dx;
        }

        this.triggerZoomAnimation();
        this.zoomScale = z;
        this.panX = -rdx * z;
        this.panY = -rdy * z;

        var pad = 0.014;
        var sx0 = clamp(xmin - pad, 0, 1);
        var sy0 = clamp(ymin - pad, 0, 1);
        var sx1 = clamp(xmax + pad, 0, 1);
        var sy1 = clamp(ymax + pad, 0, 1);
        this.pinnedSpotlight = {
          x: Math.round(sx0 * 1000),
          y: Math.round(sy0 * 1000),
          w: Math.max(24, Math.round((sx1 - sx0) * 1000)),
          h: Math.max(24, Math.round((sy1 - sy0) * 1000)),
        };
        this.scheduleViewportSync();
      },

      selectComponent(idx, shouldZoom) {
        if (idx < 0 || idx >= this.components.length) return;
        this.selectedCompIdx = idx;
        this.selectedSilkIdx = null;
        this.rightTab = "components";
        var comp = this.components[idx];
        if (comp && comp.bbox && shouldZoom) {
          this.focusNormalizedRegion(
            comp.bbox.xmin,
            comp.bbox.ymin,
            comp.bbox.xmax,
            comp.bbox.ymax,
            2.4
          );
        }
      },

      cyclePillGroup() {
        var cur = PILL_GROUPS.indexOf(this.pillGroupMode);
        this.pillGroupMode = PILL_GROUPS[(cur + 1) % PILL_GROUPS.length];
      },

      stepActivePart(delta) {
        if (this.pillGroupMode === "silk" && this.silkscreenMarkers.length > 0) {
          var curS = this.selectedSilkIdx === null ? 0 : this.selectedSilkIdx;
          var nextS = (curS + delta + this.silkscreenMarkers.length) % this.silkscreenMarkers.length;
          this.jumpToSilkscreen(nextS);
          return;
        }
        if (this.components.length === 0) return;
        var cur = this.selectedCompIdx === null ? 0 : this.selectedCompIdx;
        var next = (cur + delta + this.components.length) % this.components.length;
        this.selectComponent(next, this.isZoomedIn || this.viewMode === "loupe");
      },

      openComponentInLoupe(idx) {
        this.selectComponent(idx, false);
        this.viewMode = "loupe";
        this.$nextTick(() => this.renderLoupeCanvas());
      },

      jumpToSilkscreen(idx) {
        if (idx < 0 || idx >= this.silkscreenMarkers.length) return;
        this.selectedSilkIdx = idx;
        var m = this.silkscreenMarkers[idx];
        this.focusNormalizedRegion(m.xmin, m.ymin, m.xmax, m.ymax, 3.0);
      },

      renderMiniCrop() {
        var canvas = this.$refs.miniCropCanvas;
        var comp = this.activeComponent;
        if (!canvas || !comp || !comp.bbox) return;
        var ctx = canvas.getContext("2d");
        var img = this.$refs.boardImg;
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        if (!img || !img.complete || !img.naturalWidth) {
          ctx.fillStyle = "#0b253c";
          ctx.fillRect(0, 0, canvas.width, canvas.height);
          ctx.fillStyle = "#e2e8f0";
          ctx.font = "bold 12px monospace";
          ctx.textAlign = "center";
          ctx.fillText((comp.designator || "#").slice(0, 6), 32, 36);
          return;
        }
        var nw = img.naturalWidth;
        var nh = img.naturalHeight;
        var padX = (comp.bbox.xmax - comp.bbox.xmin) * 0.2;
        var padY = (comp.bbox.ymax - comp.bbox.ymin) * 0.2;
        var x0 = clamp(comp.bbox.xmin - padX, 0, 0.98);
        var y0 = clamp(comp.bbox.ymin - padY, 0, 0.98);
        var x1 = clamp(comp.bbox.xmax + padX, x0 + 0.01, 1);
        var y1 = clamp(comp.bbox.ymax + padY, y0 + 0.01, 1);
        var sx = Math.round(x0 * nw);
        var sy = Math.round(y0 * nh);
        var sw = Math.max(8, Math.round((x1 - x0) * nw));
        var sh = Math.max(8, Math.round((y1 - y0) * nh));
        ctx.drawImage(img, sx, sy, sw, sh, 0, 0, canvas.width, canvas.height);
      },

      renderLoupeCanvas() {
        var canvas = this.$refs.loupeCanvas;
        var img = this.$refs.boardImg;
        var comp = this.activeComponent;
        if (!canvas || !comp || !comp.bbox) return;
        var ctx = canvas.getContext("2d");
        if (!img || !img.complete || !img.naturalWidth) {
          canvas.width = 480;
          canvas.height = 300;
          ctx.fillStyle = "#0b1320";
          ctx.fillRect(0, 0, canvas.width, canvas.height);
          ctx.strokeStyle = "#22d3ee";
          ctx.lineWidth = 2;
          ctx.strokeRect(24, 24, canvas.width - 48, canvas.height - 48);
          ctx.fillStyle = "#e2e8f0";
          ctx.font = "bold 18px monospace";
          ctx.fillText(this.formatBoxBadge(comp, this.selectedCompIdx) + " · " + (comp.part_name || ""), 42, 135);
          if (comp.ocr_text) {
            ctx.fillStyle = "#22d3ee";
            ctx.font = "15px monospace";
            ctx.fillText("OCR: " + comp.ocr_text.replace(/\n/g, " / "), 42, 170);
          }
          return;
        }
        var nw = img.naturalWidth;
        var nh = img.naturalHeight;
        var padX = (comp.bbox.xmax - comp.bbox.xmin) * 0.22;
        var padY = (comp.bbox.ymax - comp.bbox.ymin) * 0.22;
        var x0 = clamp(comp.bbox.xmin - padX, 0, 0.98);
        var y0 = clamp(comp.bbox.ymin - padY, 0, 0.98);
        var x1 = clamp(comp.bbox.xmax + padX, x0 + 0.02, 1.0);
        var y1 = clamp(comp.bbox.ymax + padY, y0 + 0.02, 1.0);
        var sx = Math.round(x0 * nw);
        var sy = Math.round(y0 * nh);
        var sw = Math.max(16, Math.round((x1 - x0) * nw));
        var sh = Math.max(16, Math.round((y1 - y0) * nh));

        var rot = this.rotationDeg % 360;
        var outW = rot === 90 || rot === 270 ? sh : sw;
        var outH = rot === 90 || rot === 270 ? sw : sh;
        var scale = clamp(560 / Math.max(outW, outH), 0.5, 4.0);
        canvas.width = Math.round(outW * scale);
        canvas.height = Math.round(outH * scale);

        ctx.save();
        if (this.highContrast) {
          ctx.filter = "contrast(1.42) brightness(1.08)";
        }
        ctx.translate(canvas.width / 2, canvas.height / 2);
        ctx.rotate((rot * Math.PI) / 180);
        var drawW = Math.round(sw * scale);
        var drawH = Math.round(sh * scale);
        ctx.drawImage(img, sx, sy, sw, sh, -drawW / 2, -drawH / 2, drawW, drawH);
        ctx.restore();
      },

      // ------------------------------------------------------------------
      // Manual Trace / Net Overlay Drawing & Custom Silkscreen Pinning
      // ------------------------------------------------------------------
      startTraceDraw() {
        this.viewMode = "overview";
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

      onCanvasOverlayClick(evt) {
        if (this.spacePressed) return;
        var pt = this.eventToNormalizedPoint(evt);
        if (!pt) return;

        if (this.drawTraceMode) {
          var pinLbl = (this.draftTrace.nextPinLabel || "").trim();
          this.draftTrace.points.push({
            x: pt.x,
            y: pt.y,
            pin_label: pinLbl || "P" + (this.draftTrace.points.length + 1),
          });
          this.draftTrace.nextPinLabel = "";
          return;
        }

        if (this.pinSilkscreenMode) {
          var lbl = (this.newSilkLabel || "TP").trim() || "TP";
          var idx = this.silkscreenMarkers.length + 1;
          var marker = {
            id: "silk-custom-" + Date.now(),
            label: lbl,
            kind: this.newSilkKind || "test_point",
            xmin: clamp(pt.x - 0.04, 0, 0.96),
            ymin: clamp(pt.y - 0.025, 0, 0.96),
            xmax: clamp(pt.x + 0.04, 0.04, 1),
            ymax: clamp(pt.y + 0.025, 0.04, 1),
            x: pt.x,
            y: pt.y,
            notes: "",
          };
          this.silkscreenMarkers.push(marker);
          this.pinSilkscreenMode = false;
          this.selectedSilkIdx = idx - 1;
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
          this.errorMsg = "Click at least one probe point or two pads on the board to create a trace overlay.";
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
        if (this.drawTraceMode && this.draftTrace && Array.isArray(this.draftTrace.points) && this.draftTrace.points.length > 0) {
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
        var xs = tr.points.map(function (p) { return p.x; });
        var ys = tr.points.map(function (p) { return p.y; });
        var xmin = clamp(Math.min.apply(null, xs) - 0.05, 0, 1);
        var ymin = clamp(Math.min.apply(null, ys) - 0.05, 0, 1);
        var xmax = clamp(Math.max.apply(null, xs) + 0.05, 0, 1);
        var ymax = clamp(Math.max.apply(null, ys) + 0.05, 0, 1);
        this.focusNormalizedRegion(xmin, ymin, xmax, ymax, 2.3);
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
            window.htmx.ajax("GET", "/items/" + itemId + "/drawer", { target: "#item-drawer-body", swap: "innerHTML" });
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

      async addComponentToInventory(idx) {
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
            item_id: comp.stock && comp.stock.item_id ? comp.stock.item_id : comp.matched_item_id || null,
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
  }

  window.pcbInspectorWorkspace = createPcbInspectorWorkspace;
  document.addEventListener("alpine:init", function () {
    if (window.Alpine) {
      window.Alpine.data("pcbInspectorWorkspace", createPcbInspectorWorkspace);
    }
  });
})();
