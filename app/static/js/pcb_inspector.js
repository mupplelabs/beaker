/* =========================================================================
   BEAKER — PCB Inspector v2 Workspace Controller (Issue #44)
   Full-screen 62/38 visual board analysis, silkscreen jump-marks,
   manual trace/net overlays, diagnostic notes & local stock sync.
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

  function clamp(val, min, max) {
    return Math.max(min, Math.min(max, val));
  }

  function createPcbInspectorWorkspace() {
    return {
      // Persistence & context
      analysisId: null,
      boardTitle: "",
      boardRevision: "",
      boardSummary: "",
      analysisSource: "vision_llm",
      projectId: "",
      itemId: null,
      imagePath: "",
      stagedDataUrl: "",
      selectedFile: null,
      selectedFileName: "",
      boardQuery: "",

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
      notesPreviewMode: false,
      savedListOpen: false,
      intakeExpanded: true,

      // Left stage viewport state (Overview | Marking Loupe, Zoom, Pan, Rotate, Contrast)
      viewMode: "overview",
      zoomScale: 1,
      maxZoom: 5.5,
      panX: 0,
      panY: 0,
      rotationDeg: 0,
      highContrast: false,
      isPanning: false,
      panStartX: 0,
      panStartY: 0,
      panOriginX: 0,
      panOriginY: 0,
      pointerMoved: false,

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

      // Async status & feedback banners (Doherty Threshold < 400ms)
      analyzing: false,
      saving: false,
      actionBusy: false,
      statusMsg: "",
      errorMsg: "",
      pblFeedback: {},

      init() {
        var bootEl = document.getElementById("pcb-inspector-bootstrap");
        if (bootEl && bootEl.textContent) {
          try {
            var boot = JSON.parse(bootEl.textContent);
            this.canEdit = Boolean(boot.can_edit_analysis);
            this.canSave = Boolean(boot.can_save_analysis);
            this.canCreateItem = Boolean(boot.can_create_item);
            this.canTriggerHardware = Boolean(boot.can_trigger_hardware);
            this.savedAnalyses = Array.isArray(boot.saved_analyses) ? boot.saved_analyses : [];
            this.editableProjects = Array.isArray(boot.editable_projects) ? boot.editable_projects : [];
            this.storageLocations = Array.isArray(boot.storage_locations) ? boot.storage_locations : [];

            if (boot.prefill_project_id) {
              this.projectId = String(boot.prefill_project_id);
              this.targetBomProjectId = String(boot.prefill_project_id);
            } else if (this.editableProjects.length > 0) {
              this.targetBomProjectId = String(this.editableProjects[0].id);
            }

            if (boot.initial_analysis) {
              this.applyAnalysisPayload(boot.initial_analysis);
              this.intakeExpanded = false;
            } else if (boot.prefill_item) {
              this.itemId = boot.prefill_item.id || null;
              this.boardQuery = boot.prefill_item.name || "";
              if (boot.prefill_item.image_path) {
                this.imagePath = boot.prefill_item.image_path;
              }
            } else if (boot.prefill_preset) {
              this.boardQuery = boot.prefill_preset;
              this.analyzeBoard();
            }
          } catch (_err) {
            // Keep clean empty state if bootstrap JSON fails
          }
        }

        this.$watch("viewMode", (mode) => {
          if (mode === "loupe") {
            this.$nextTick(() => this.renderLoupeCanvas());
          }
        });
        this.$watch("selectedCompIdx", () => {
          if (this.viewMode === "loupe") {
            this.$nextTick(() => this.renderLoupeCanvas());
          }
        });
        this.$watch("rotationDeg", () => {
          if (this.viewMode === "loupe") {
            this.$nextTick(() => this.renderLoupeCanvas());
          }
        });
        this.$watch("highContrast", () => {
          if (this.viewMode === "loupe") {
            this.$nextTick(() => this.renderLoupeCanvas());
          }
        });
      },

      get hasActiveBoard() {
        return Boolean(
          this.imagePath ||
            this.stagedDataUrl ||
            this.components.length > 0 ||
            this.silkscreenMarkers.length > 0 ||
            this.boardTitle
        );
      },

      get displayImageUrl() {
        return this.stagedDataUrl || this.imagePath || "";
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

      applyAnalysisPayload(data) {
        if (!data) return;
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
          this.selectedFile = null;
        }
        this.components = Array.isArray(data.components)
          ? data.components
          : Array.isArray(data.subcomponents)
          ? data.subcomponents
          : [];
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
        this.resetViewport();
      },

      startNewSession() {
        this.stopWebcam();
        this.analysisId = null;
        this.boardTitle = "";
        this.boardRevision = "";
        this.boardSummary = "";
        this.imagePath = "";
        this.stagedDataUrl = "";
        this.selectedFile = null;
        this.selectedFileName = "";
        this.boardQuery = "";
        this.components = [];
        this.silkscreenMarkers = [];
        this.traceOverlays = [];
        this.notesMd = "";
        this.selectedCompIdx = null;
        this.selectedSilkIdx = null;
        this.pinnedSpotlight = null;
        this.intakeExpanded = true;
        this.statusMsg = "";
        this.errorMsg = "";
        this.resetViewport();
      },

      usePreset(presetName) {
        this.boardQuery = presetName;
        this.analyzeBoard();
      },

      onFileSelected(evt) {
        var file = evt && evt.target && evt.target.files ? evt.target.files[0] : null;
        if (!file) return;
        this.selectedFile = file;
        this.selectedFileName = file.name;
        var reader = new FileReader();
        reader.onload = (e) => {
          this.stagedDataUrl = String((e && e.target && e.target.result) || "");
        };
        reader.readAsDataURL(file);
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

      snapWebcam() {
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
        this.stagedDataUrl = canvas.toDataURL("image/jpeg", 0.9);
        this.selectedFile = null;
        this.selectedFileName = "webcam_pcb_snapshot.jpg";
        this.stopWebcam();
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
        this.analyzing = true;
        this.errorMsg = "";
        this.statusMsg = "";
        try {
          var fd = new FormData();
          fd.append("board_query", this.boardQuery || "");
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
          });
          var payload = await resp.json();
          if (!resp.ok || !payload.ok) {
            this.errorMsg = payload.detail || payload.error || "PCB analysis failed.";
            return;
          }
          var keepNotes = this.notesMd;
          var keepTraces = this.traceOverlays;
          this.applyAnalysisPayload(payload.analysis);
          if (keepNotes && !this.notesMd) this.notesMd = keepNotes;
          if (keepTraces.length > 0 && this.traceOverlays.length === 0) {
            this.traceOverlays = keepTraces;
          }
          this.intakeExpanded = false;
          this.statusMsg = "Board analyzed (" + this.components.length + " components, " + this.silkscreenMarkers.length + " silkscreen markers).";
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        } finally {
          this.analyzing = false;
        }
      },

      async saveAnalysis() {
        if (!this.canSave) return;
        this.saving = true;
        this.errorMsg = "";
        this.statusMsg = "";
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
          };
          var url = this.analysisId
            ? "/api/pcb-inspector/analyses/" + this.analysisId
            : "/api/pcb-inspector/analyses";
          var method = this.analysisId ? "PUT" : "POST";
          var resp = await fetch(url, {
            method: method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          });
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Failed to save PCB analysis.";
            return;
          }
          this.analysisId = data.analysis.id;
          this.components = data.analysis.components || this.components;
          this.statusMsg = "Saved PCB analysis #" + this.analysisId + ".";
          await this.refreshSavedList();
          if (window.history && window.history.replaceState) {
            window.history.replaceState({}, "", "/tools/pcb-inspector?analysis_id=" + this.analysisId);
          }
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        } finally {
          this.saving = false;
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
        this.errorMsg = "";
        this.statusMsg = "";
        try {
          var resp = await fetch("/api/pcb-inspector/analyses/" + id);
          var data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Could not load PCB analysis.";
            return;
          }
          this.applyAnalysisPayload(data.analysis);
          this.savedListOpen = false;
          this.intakeExpanded = false;
          if (window.history && window.history.replaceState) {
            window.history.replaceState({}, "", "/tools/pcb-inspector?analysis_id=" + id);
          }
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
              this.analysisId = null;
            }
            await this.refreshSavedList();
            this.statusMsg = "Deleted PCB analysis #" + id + ".";
          }
        } catch (_e) {}
      },

      // ------------------------------------------------------------------
      // Stage Viewport: Zoom, Pan, Rotate, Contrast, Spotlight & Jump-Marks
      // ------------------------------------------------------------------
      stageTransformStyle() {
        var parts = [
          "translate3d(" + this.panX.toFixed(1) + "px, " + this.panY.toFixed(1) + "px, 0)",
          "scale(" + this.zoomScale.toFixed(3) + ")",
        ];
        if (this.rotationDeg % 360 !== 0) {
          parts.push("rotate(" + (this.rotationDeg % 360) + "deg)");
        }
        return (
          "transform: " +
          parts.join(" ") +
          "; --bbox-zoom: " +
          this.zoomScale.toFixed(3) +
          ";"
        );
      },

      stageImageFilterStyle() {
        if (!this.highContrast) return "";
        return "filter: contrast(1.38) brightness(1.06) saturate(1.12);";
      },

      stepZoom(dir) {
        var next = clamp(this.zoomScale + dir * 0.45, 1.0, this.maxZoom);
        this.zoomScale = next;
        if (next <= 1.01) {
          this.panX = 0;
          this.panY = 0;
        }
      },

      onWheelZoom(evt) {
        if (this.viewMode !== "overview") return;
        var delta = evt.deltaY < 0 ? 0.28 : -0.28;
        var next = clamp(this.zoomScale + delta, 1.0, this.maxZoom);
        this.zoomScale = next;
        if (next <= 1.01) {
          this.panX = 0;
          this.panY = 0;
        }
      },

      resetViewport() {
        this.zoomScale = 1;
        this.panX = 0;
        this.panY = 0;
        this.pinnedSpotlight = null;
      },

      rotateStage() {
        this.rotationDeg = (this.rotationDeg + 90) % 360;
      },

      toggleContrast() {
        this.highContrast = !this.highContrast;
      },

      onStagePointerDown(evt) {
        if (this.viewMode !== "overview") return;
        if (this.drawTraceMode || this.pinSilkscreenMode) return;
        if (evt.button !== undefined && evt.button !== 0 && evt.button !== 1) return;
        this.isPanning = true;
        this.pointerMoved = false;
        this.panStartX = evt.clientX;
        this.panStartY = evt.clientY;
        this.panOriginX = this.panX;
        this.panOriginY = this.panY;
      },

      onStagePointerMove(evt) {
        if (!this.isPanning) return;
        var dx = evt.clientX - this.panStartX;
        var dy = evt.clientY - this.panStartY;
        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
          this.pointerMoved = true;
        }
        if (this.zoomScale > 1.01 || Math.abs(dx) > 4 || Math.abs(dy) > 4) {
          this.panX = this.panOriginX + dx;
          this.panY = this.panOriginY + dy;
        }
      },

      onStagePointerUp() {
        this.isPanning = false;
      },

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
          w: Math.max(24, Math.round((x1 - x0) * 1000)),
          h: Math.max(24, Math.round((y1 - y0) * 1000)),
        };
      },

      focusNormalizedRegion(xmin, ymin, xmax, ymax, targetZoom) {
        this.viewMode = "overview";
        var cx = (xmin + xmax) / 2;
        var cy = (ymin + ymax) / 2;
        var z = clamp(targetZoom || 2.6, 1.6, this.maxZoom);
        var stageEl = this.$refs.pcbStageEl;
        var vpEl = this.$refs.pcbViewportEl;
        var baseW = stageEl ? stageEl.offsetWidth : (vpEl ? vpEl.clientWidth * 0.85 : 520);
        var baseH = stageEl ? stageEl.offsetHeight : (vpEl ? vpEl.clientHeight * 0.85 : 380);

        // Account for stage rotation around (0.5, 0.5)
        var dx = cx - 0.5;
        var dy = cy - 0.5;
        var rot = this.rotationDeg % 360;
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

        this.zoomScale = z;
        this.panX = -rdx * baseW * z;
        this.panY = -rdy * baseH * z;

        var pad = 0.015;
        var sx0 = clamp(xmin - pad, 0, 1);
        var sy0 = clamp(ymin - pad, 0, 1);
        var sx1 = clamp(xmax + pad, 0, 1);
        var sy1 = clamp(ymax + pad, 0, 1);
        this.pinnedSpotlight = {
          x: Math.round(sx0 * 1000),
          y: Math.round(sy0 * 1000),
          w: Math.max(28, Math.round((sx1 - sx0) * 1000)),
          h: Math.max(28, Math.round((sy1 - sy0) * 1000)),
        };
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
            2.35
          );
        }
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
        this.focusNormalizedRegion(
          m.xmin,
          m.ymin,
          m.xmax,
          m.ymax,
          3.0
        );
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
          ctx.fillText((comp.designator || "") + " · " + (comp.part_name || ""), 42, 135);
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
        var scale = clamp(560 / Math.max(outW, outH), 0.5, 3.0);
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
      eventToNormalizedPoint(evt) {
        var stageEl = this.$refs.pcbStageEl;
        if (!stageEl) return null;
        var rect = stageEl.getBoundingClientRect();
        if (!rect.width || !rect.height) return null;
        var rx = clamp((evt.clientX - rect.left) / rect.width, 0, 1);
        var ry = clamp((evt.clientY - rect.top) / rect.height, 0, 1);
        var rot = this.rotationDeg % 360;
        var x = rx;
        var y = ry;
        if (rot === 90) {
          x = ry;
          y = 1 - rx;
        } else if (rot === 180) {
          x = 1 - rx;
          y = 1 - ry;
        } else if (rot === 270) {
          x = 1 - ry;
          y = rx;
        }
        return {
          x: Number(x.toFixed(4)),
          y: Number(y.toFixed(4)),
        };
      },

      startTraceDraw() {
        this.viewMode = "overview";
        this.pinSilkscreenMode = false;
        this.showTraces = true;
        this.drawTraceMode = true;
        this.rightTab = "silkscreen";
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
            xmin: clamp(pt.x - 0.045, 0, 0.95),
            ymin: clamp(pt.y - 0.028, 0, 0.95),
            xmax: clamp(pt.x + 0.045, 0.05, 1),
            ymax: clamp(pt.y + 0.028, 0.05, 1),
            x: pt.x,
            y: pt.y,
            notes: "",
          };
          this.silkscreenMarkers.push(marker);
          this.pinSilkscreenMode = false;
          this.selectedSilkIdx = idx - 1;
          this.statusMsg = "Pinned silkscreen marker '" + lbl + "'.";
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
        this.statusMsg = "Added trace overlay '" + autoLabel + "'.";
      },

      tracePolylinePoints(points) {
        if (!Array.isArray(points)) return "";
        return points
          .map(function (p) {
            return (p.x * 1000).toFixed(1) + "," + (p.y * 1000).toFixed(1);
          })
          .join(" ");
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
      },

      removeSilkscreenMarker(idx) {
        this.silkscreenMarkers.splice(idx, 1);
        if (this.selectedSilkIdx === idx) this.selectedSilkIdx = null;
      },

      // ------------------------------------------------------------------
      // Stock Actions: Pick-by-Light, Add to Inventory, Add to Project BOM, CSV
      // ------------------------------------------------------------------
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
        } catch (err) {
          this.errorMsg = String((err && err.message) || err);
        } finally {
          this.actionBusy = false;
        }
      },

      async exportBomCsv() {
        if (this.analysisId) {
          window.location.href = "/api/pcb-inspector/analyses/" + this.analysisId + "/export-csv";
          return;
        }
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
