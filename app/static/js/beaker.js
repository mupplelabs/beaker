/* =========================================================================
   BEAKER Kiosk Client Helpers — Theme Toggle, i18n Lookup, QR Scanner &
   Offline Part-DB Footprint Picker
   ========================================================================= */

window.beakerT = function beakerT(dottedKey, vars = {}) {
  const dict = window.BEAKER_I18N || {};
  let node = dict;
  for (const part of String(dottedKey).split(".")) {
    if (node && typeof node === "object" && part in node) {
      node = node[part];
    } else {
      return dottedKey;
    }
  }
  let out = typeof node === "string" ? node : dottedKey;
  for (const [k, v] of Object.entries(vars)) {
    out = out.replaceAll(`{${k}}`, String(v));
  }
  return out;
};

window.toggleBeakerTheme = function toggleBeakerTheme() {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const root = document.documentElement;
  const current = root.getAttribute("data-theme") || "dark";
  const next = current === "dark" ? "light" : "dark";
  root.setAttribute("data-theme", next);
  if (meta) {
    meta.setAttribute("content", next);
  }
  try {
    localStorage.setItem("beaker_theme", next);
  } catch (_err) {
    // Ignore storage block in restricted kiosk browsers
  }
};

window.addEventListener("storage", (event) => {
  if (event.key === "beaker_theme" && event.newValue) {
    document.documentElement.setAttribute("data-theme", event.newValue);
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute("content", event.newValue);
  }
});

document.addEventListener("alpine:init", () => {
  // -----------------------------------------------------------------------
  // Adaptive App-Shell Controller (Sidebar, Touch-Kiosk, Omni-Search, Drawers)
  // -----------------------------------------------------------------------
  Alpine.data("appShell", (initialAiRunning = false, initialJobId = "", serverForceKiosk = false) => ({
    sidebarCollapsed: false,
    kioskMode: Boolean(serverForceKiosk),
    inventoryMenuOpen: true,
    toolsDrawerOpen: false,
    itemDrawerOpen: false,
    itemDrawerLoading: false,
    activeDrawerItemId: null,
    omniOpen: false,
    mobileOmniOpen: false,
    omniQuery: "",
    aiJobRunning: Boolean(initialAiRunning),
    aiJobId: initialJobId || "",

    init() {
      try {
        const params = new URLSearchParams(window.location.search);
        const qpKiosk = (params.get("kiosk") || "").trim().toLowerCase();
        if (qpKiosk === "1" || qpKiosk === "true") {
          this.kioskMode = true;
          sessionStorage.setItem("beaker_kiosk_session", "true");
        } else if (qpKiosk === "0" || qpKiosk === "false") {
          this.kioskMode = false;
          sessionStorage.setItem("beaker_kiosk_session", "false");
        } else {
          const sessKiosk = sessionStorage.getItem("beaker_kiosk_session");
          if (sessKiosk === "true") {
            this.kioskMode = true;
          } else if (sessKiosk === "false") {
            this.kioskMode = false;
          } else {
            this.kioskMode = Boolean(serverForceKiosk);
          }
        }

        const storedSidebar = localStorage.getItem("beaker_sidebar_collapsed");
        if (window.innerWidth <= 1024) {
          this.sidebarCollapsed = true;
        } else if (storedSidebar !== null) {
          this.sidebarCollapsed = storedSidebar === "true";
        }
      } catch (_err) {}

      this.applyKioskBodyClass();

      window.addEventListener("beaker-close-drawers", () => {
        this.toolsDrawerOpen = false;
        this.itemDrawerOpen = false;
        this.omniOpen = false;
        this.mobileOmniOpen = false;
      });

      window.addEventListener("beaker-open-item-drawer", (ev) => {
        if (ev.detail && ev.detail.itemId) {
          this.openItemDrawer(ev.detail.itemId);
        }
      });

      document.body.addEventListener("beakerAiJobState", (ev) => {
        if (ev && ev.detail) {
          this.aiJobRunning = Boolean(ev.detail.running);
          this.aiJobId = ev.detail.jobId || "";
        }
      });
    },

    applyOmniToken(token) {
      const cleanToken = String(token || "").trim();
      if (!cleanToken) return;
      const curr = (this.omniQuery || "").trim();
      if (cleanToken.endsWith(":")) {
        this.omniQuery = curr ? `${curr} ${cleanToken}` : cleanToken;
      } else {
        const parts = curr ? curr.split(/\s+/) : [];
        const idx = parts.findIndex((p) => p.toLowerCase() === cleanToken.toLowerCase());
        if (idx >= 0) {
          parts.splice(idx, 1);
        } else {
          const prefix = cleanToken.split(":")[0].toLowerCase() + ":";
          const filtered = parts.filter((p) => !p.toLowerCase().startsWith(prefix));
          filtered.unshift(cleanToken);
          this.omniQuery = filtered.join(" ");
        }
        if (idx >= 0) {
          this.omniQuery = parts.join(" ");
        }
      }
      this.omniOpen = true;
      this.$nextTick(() => {
        const input = document.getElementById("omni-search-input");
        if (input) {
          input.focus();
          input.dispatchEvent(new Event("input", { bubbles: true }));
          if (typeof htmx !== "undefined" && this.omniQuery.trim()) {
            htmx.trigger(input, "search");
          }
        }
      });
    },

    applyKioskBodyClass() {
      document.body.classList.toggle("kiosk-mode", Boolean(this.kioskMode));
    },

    toggleSidebar() {
      this.sidebarCollapsed = !this.sidebarCollapsed;
      try {
        localStorage.setItem("beaker_sidebar_collapsed", String(this.sidebarCollapsed));
      } catch (_err) {}
    },

    toggleKioskMode() {
      this.setKioskMode(!this.kioskMode);
    },

    setKioskMode(enabled) {
      this.kioskMode = Boolean(enabled);
      this.applyKioskBodyClass();
      try {
        sessionStorage.setItem("beaker_kiosk_session", String(this.kioskMode));
      } catch (_err) {}
    },

    openQrScanner() {
      this.mobileOmniOpen = false;
      this.omniOpen = false;
      window.dispatchEvent(new CustomEvent("open-qr-modal"));
    },

    openMobileOmni() {
      this.toolsDrawerOpen = false;
      this.itemDrawerOpen = false;
      this.mobileOmniOpen = true;
      this.omniOpen = true;
      this.$nextTick(() => {
        const input = document.getElementById("omni-search-input");
        if (input) {
          input.focus();
          input.select();
        }
      });
    },

    closeMobileOmni() {
      this.mobileOmniOpen = false;
      this.omniOpen = false;
    },

    openToolsDrawer() {
      this.itemDrawerOpen = false;
      this.omniOpen = false;
      this.mobileOmniOpen = false;
      this.toolsDrawerOpen = true;
    },

    closeToolsDrawer() {
      this.toolsDrawerOpen = false;
    },

    async openItemDrawer(itemId) {
      if (!itemId) return;
      this.toolsDrawerOpen = false;
      this.omniOpen = false;
      this.mobileOmniOpen = false;
      this.activeDrawerItemId = itemId;
      this.itemDrawerOpen = true;
      this.itemDrawerLoading = true;

      const container = document.getElementById("item-detail-drawer-body");
      try {
        if (typeof htmx !== "undefined" && container) {
          await htmx.ajax("GET", `/items/${encodeURIComponent(itemId)}/drawer`, {
            target: "#item-detail-drawer-body",
            swap: "innerHTML",
          });
        } else if (container) {
          const resp = await fetch(`/items/${encodeURIComponent(itemId)}/drawer`);
          if (resp.ok) {
            container.innerHTML = await resp.text();
          }
        }
      } catch (_err) {
        window.location.href = `/items/${encodeURIComponent(itemId)}`;
      } finally {
        this.itemDrawerLoading = false;
      }
    },

    closeItemDrawer() {
      this.itemDrawerOpen = false;
    },

    closeOmni() {
      if (!this.mobileOmniOpen) {
        this.omniOpen = false;
      }
    },

    onGlobalKeydown(event) {
      if (event.key === "Escape") {
        if (this.toolsDrawerOpen || this.itemDrawerOpen || this.omniOpen || this.mobileOmniOpen) {
          this.toolsDrawerOpen = false;
          this.itemDrawerOpen = false;
          this.omniOpen = false;
          this.mobileOmniOpen = false;
        }
        return;
      }
      const isCmdK = (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k";
      const tag = (event.target && event.target.tagName) || "";
      const inEditable =
        tag === "INPUT" ||
        tag === "TEXTAREA" ||
        tag === "SELECT" ||
        Boolean(event.target && event.target.isContentEditable);

      if (isCmdK || (event.key === "/" && !inEditable && !event.metaKey && !event.ctrlKey && !event.altKey)) {
        event.preventDefault();
        if (window.innerWidth < 768) {
          this.openMobileOmni();
        } else {
          const input = document.getElementById("omni-search-input");
          if (input) {
            input.focus();
            input.select();
          }
        }
      }
    },
  }));

  // -----------------------------------------------------------------------
  // In-Browser QR & Barcode Scanner Modal Controller (html5-qrcode)
  // -----------------------------------------------------------------------
  Alpine.data("qrScannerModal", () => ({
    scanning: false,
    manualCode: "",
    statusText: window.beakerT("scanner.status_idle"),
    errorText: "",
    qrInstance: null,

    init() {
      window.addEventListener("open-qr-modal", () => this.openModal());
    },

    openModal() {
      const dlg = this.$refs.dialog;
      if (dlg && !dlg.open) {
        dlg.showModal();
      }
      this.errorText = "";
    },

    async closeModal() {
      await this.stopCamera();
      const dlg = this.$refs.dialog;
      if (dlg && dlg.open) {
        dlg.close();
      }
    },

    async startCamera() {
      this.errorText = "";
      if (typeof Html5Qrcode === "undefined") {
        this.errorText = window.beakerT("scanner.error_camera");
        return;
      }
      try {
        if (!this.qrInstance) {
          this.qrInstance = new Html5Qrcode("beaker-qr-reader");
        }
        this.scanning = true;
        this.statusText = window.beakerT("scanner.status_scanning");
        await this.qrInstance.start(
          { facingMode: "environment" },
          { fps: 10, qrbox: { width: 230, height: 230 } },
          async (decodedText) => {
            await this.resolveCode(decodedText);
          },
          () => {}
        );
      } catch (_err) {
        this.scanning = false;
        this.errorText = window.beakerT("scanner.error_camera");
      }
    },

    async stopCamera() {
      if (this.qrInstance && this.scanning) {
        try {
          await this.qrInstance.stop();
        } catch (_err) {
          // Ignore stop race
        }
      }
      this.scanning = false;
    },

    async submitManual() {
      if (!this.manualCode.trim()) return;
      await this.resolveCode(this.manualCode.trim());
    },

    async resolveCode(raw) {
      this.errorText = "";
      try {
        const resp = await fetch(`/api/qr/resolve?code=${encodeURIComponent(raw)}`);
        if (!resp.ok) {
          this.errorText = window.beakerT("scanner.error_not_found");
          return;
        }
        const data = await resp.json();
        this.statusText = window.beakerT("scanner.status_found", { code: data.code || raw });
        await this.stopCamera();
        window.location.href = data.redirect_url;
      } catch (_err) {
        this.errorText = window.beakerT("scanner.error_not_found");
      }
    },
  }));

  // -----------------------------------------------------------------------
  // Reusable PartLens Bounding-Box Spotlight & Crosshair Stage Controller
  // -----------------------------------------------------------------------
  Alpine.data("bboxPhotoStage", () => ({
    hoveredBox: null,
    spotlightRect: { x: 0, y: 0, w: 0, h: 0 },
    crosshairVisible: false,
    crosshairX: 500,
    crosshairY: 500,

    setHoveredBox(x, y, w, h, idx) {
      const nextRect = {
        x: Number(x) || 0,
        y: Number(y) || 0,
        w: Number(w) || 0,
        h: Number(h) || 0,
      };
      this.spotlightRect = nextRect;
      this.hoveredBox = {
        ...nextRect,
        idx: Number(idx) || 0,
      };
    },

    clearHoveredBox(idx) {
      if (this.hoveredBox && (idx === undefined || this.hoveredBox.idx === idx)) {
        this.hoveredBox = null;
      }
    },

    onStageMouseMove(event) {
      const el = this.$refs.stageEl || event.currentTarget;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = ((event.clientX - rect.left) / rect.width) * 1000;
      const ny = ((event.clientY - rect.top) / rect.height) * 1000;
      this.crosshairX = Math.max(0, Math.min(1000, Math.round(nx * 10) / 10));
      this.crosshairY = Math.max(0, Math.min(1000, Math.round(ny * 10) / 10));
      this.crosshairVisible = true;
    },

    onStageMouseLeave() {
      this.crosshairVisible = false;
      this.hoveredBox = null;
    },
  }));

  // -----------------------------------------------------------------------
  // Offline Part-DB / KiCad Footprint Picker & Single-Item Inspector State
  // -----------------------------------------------------------------------
  Alpine.data("footprintPicker", (initialId = "", initialImg = "", initialBatchCount = 0) => ({
    footprintValue: initialId || "",
    previewImageUrl: initialImg || "",
    previewLibrary: "",
    currentIndex: 0,
    activeGroup: 1,
    targetBatchIdx: null,
    batchTotal: Math.max(1, Number(initialBatchCount) || 1),
    itemFootprints: {},
    excludedMap: {},
    query: "",
    group: "all",
    results: [],
    loading: false,

    get totalItems() {
      return this.batchTotal;
    },

    get selectedBatchCount() {
      let cnt = 0;
      for (let i = 0; i < this.batchTotal; i++) {
        if (!this.excludedMap[i]) cnt++;
      }
      return cnt;
    },

    isIncluded(idx) {
      return !this.excludedMap[idx];
    },

    toggleBatchItem(idx) {
      this.excludedMap = { ...this.excludedMap, [idx]: !this.excludedMap[idx] };
    },

    selectAllBatch() {
      this.excludedMap = {};
    },

    deselectAllBatch() {
      const next = {};
      for (let i = 0; i < this.batchTotal; i++) {
        next[i] = true;
      }
      this.excludedMap = next;
    },

    selectItem(idx) {
      const clamped = Math.max(0, Math.min(this.batchTotal - 1, Number(idx) || 0));
      this.currentIndex = clamped;
      this.activeGroup = clamped + 1;
    },

    prevItem() {
      if (this.batchTotal <= 1) return;
      this.selectItem((this.currentIndex - 1 + this.batchTotal) % this.batchTotal);
    },

    nextItem() {
      if (this.batchTotal <= 1) return;
      this.selectItem((this.currentIndex + 1) % this.batchTotal);
    },

    stepCounterLabel() {
      return window.beakerT("capture.inspector_part_of", {
        current: this.currentIndex + 1,
        total: this.batchTotal,
      });
    },

    saveSelectedLabel() {
      const count = this.selectedBatchCount;
      if (count === 1) {
        return window.beakerT("capture.save_one_part_btn");
      }
      return window.beakerT("capture.save_n_parts_btn", { count });
    },

    fpIdFor(idx) {
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.id === "string") return entry.id;
      return idx === 0 ? this.footprintValue : "";
    },

    fpImgFor(idx) {
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.imageUrl === "string") return entry.imageUrl;
      return idx === 0 ? this.previewImageUrl : "";
    },

    fpLibFor(idx) {
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.library === "string") return entry.library;
      return idx === 0 ? this.previewLibrary : "";
    },

    init() {
      try {
        const raw = this.$el.dataset.inspectorItems;
        if (raw) {
          const parsed = JSON.parse(raw);
          if (Array.isArray(parsed)) {
            const map = {};
            parsed.forEach((it, idx) => {
              map[idx] = {
                id: it.footprint || "",
                imageUrl: it.imageUrl || "",
                library: it.library || "",
              };
            });
            this.itemFootprints = map;
            if (parsed.length > 0) {
              this.batchTotal = parsed.length;
              this.footprintValue = map[0].id || this.footprintValue;
              this.previewImageUrl = map[0].imageUrl || this.previewImageUrl;
              this.previewLibrary = map[0].library || this.previewLibrary;
            }
          }
        }
      } catch (_err) {}

      for (let i = 0; i < this.batchTotal; i++) {
        const fid = this.fpIdFor(i);
        const fimg = this.fpImgFor(i);
        if (fid && !fimg) {
          this.lookupForIndex(i, fid);
        }
      }

      window.addEventListener("beaker-apply-value", (ev) => {
        if (!ev.detail || !ev.detail.value) return;
        const activeValEl = document.getElementById(`inspector-val-${this.currentIndex}`);
        if (activeValEl) {
          activeValEl.value = ev.detail.value;
          const detailsEl = activeValEl.closest("details");
          if (detailsEl) detailsEl.open = true;
        } else if (this.$refs.valueInput) {
          this.$refs.valueInput.value = ev.detail.value;
        }
      });
    },

    focusGroup(groupIdx) {
      this.selectItem(Math.max(0, (Number(groupIdx) || 1) - 1));
    },

    onInspectorKeydown(event) {
      if (!event.altKey) return;
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        this.prevItem();
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        this.nextItem();
      }
    },

    async onFootprintInput(idx, val) {
      const clean = String(val || "");
      const prev = this.itemFootprints[idx] || { id: "", imageUrl: "", library: "" };
      this.itemFootprints = {
        ...this.itemFootprints,
        [idx]: { ...prev, id: clean },
      };
      if (idx === 0) {
        this.footprintValue = clean;
      }
      await this.lookupForIndex(idx, clean);
    },

    async lookupSingle(val) {
      await this.onFootprintInput(0, val);
    },

    async lookupForIndex(idx, val) {
      if (!val || !val.trim()) {
        this.itemFootprints = {
          ...this.itemFootprints,
          [idx]: { id: "", imageUrl: "", library: "" },
        };
        if (idx === 0) {
          this.previewImageUrl = "";
          this.previewLibrary = "";
        }
        return;
      }
      try {
        const res = await fetch(`/api/footprints/resolve?id=${encodeURIComponent(val.trim())}`);
        if (!res.ok) return;
        const data = await res.json();
        if (data.found && data.footprint) {
          const img = data.footprint.image_url || "";
          const lib = data.footprint.library || "";
          this.itemFootprints = {
            ...this.itemFootprints,
            [idx]: { id: val.trim(), imageUrl: img, library: lib },
          };
          if (idx === 0) {
            this.previewImageUrl = img;
            this.previewLibrary = lib;
          }
        }
      } catch (_e) {
        // Offline / ignore
      }
    },

    async openCatalog() {
      await this.openCatalogForBatch(0);
    },

    async openCatalogForBatch(idx) {
      const safeIdx = Number(idx) || 0;
      this.targetBatchIdx = safeIdx;
      this.selectItem(safeIdx);
      const inputEl = document.getElementById(`batch-fp-${safeIdx}`);
      const currVal = inputEl ? inputEl.value.trim() : this.fpIdFor(safeIdx);
      const dlg = this.$refs.fpDialog;
      if (dlg && !dlg.open) {
        dlg.showModal();
      }
      this.query = currVal.includes(":") ? currVal.split(":")[1] : currVal;
      await this.searchCatalog();
    },

    closeCatalog() {
      const dlg = this.$refs.fpDialog;
      if (dlg && dlg.open) {
        dlg.close();
      }
    },

    async setGroup(grp) {
      this.group = grp;
      await this.searchCatalog();
    },

    async searchCatalog() {
      this.loading = true;
      try {
        const url = `/api/footprints/search?q=${encodeURIComponent(this.query)}&group=${encodeURIComponent(this.group)}&limit=60`;
        const res = await fetch(url);
        if (res.ok) {
          const data = await res.json();
          this.results = data.footprints || [];
        }
      } finally {
        this.loading = false;
      }
    },

    selectFootprint(fp) {
      const idx = this.targetBatchIdx !== null ? this.targetBatchIdx : this.currentIndex;
      const inputEl = document.getElementById(`batch-fp-${idx}`);
      if (inputEl) {
        inputEl.value = fp.id;
      }
      this.itemFootprints = {
        ...this.itemFootprints,
        [idx]: {
          id: fp.id,
          imageUrl: fp.image_url || "",
          library: fp.library || "",
        },
      };
      if (idx === 0) {
        this.footprintValue = fp.id;
        this.previewImageUrl = fp.image_url || "";
        this.previewLibrary = fp.library || "";
      }
      this.closeCatalog();
    },
  }));

  // -----------------------------------------------------------------------
  // Multimodal Component Capture Controller (Camera, Upload & Live Webcam)
  // -----------------------------------------------------------------------
  Alpine.data("multimodalCapture", () => ({
    inputMode: "photo",
    previewUrl: "",
    previewLabel: "",
    objectUrl: null,
    webcamDataUrl: "",
    webcamActive: false,
    webcamError: "",
    mediaStream: null,

    revokeObjectUrl() {
      if (this.objectUrl) {
        try {
          URL.revokeObjectURL(this.objectUrl);
        } catch (_err) {}
        this.objectUrl = null;
      }
    },

    onCameraFile(event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
      this.webcamDataUrl = "";
      this.stopWebcam();
      this.revokeObjectUrl();
      this.objectUrl = URL.createObjectURL(file);
      this.previewUrl = this.objectUrl;
      const kb = Math.max(1, Math.round(file.size / 1024));
      this.previewLabel = `${file.name} (${kb} KB)`;
      this.webcamError = "";
    },

    onUploadFile(event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
      this.webcamDataUrl = "";
      this.stopWebcam();
      this.revokeObjectUrl();
      this.objectUrl = URL.createObjectURL(file);
      this.previewUrl = this.objectUrl;
      const kb = Math.max(1, Math.round(file.size / 1024));
      this.previewLabel = `${file.name} (${kb} KB)`;
      this.webcamError = "";
    },

    async startWebcam() {
      this.webcamError = "";
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        this.webcamError = window.beakerT("capture.webcam_unavailable");
        return;
      }
      try {
        this.stopWebcam();
        const stream = await navigator.mediaDevices.getUserMedia({
          video: {
            facingMode: { ideal: "environment" },
            width: { ideal: 1600 },
            height: { ideal: 1200 },
          },
          audio: false,
        });
        this.mediaStream = stream;
        this.webcamActive = true;
        this.$nextTick(() => {
          if (this.$refs.webcamVideo) {
            this.$refs.webcamVideo.srcObject = stream;
            this.$refs.webcamVideo.play().catch(() => {});
          }
        });
      } catch (_err) {
        this.webcamActive = false;
        this.webcamError = window.beakerT("capture.webcam_unavailable");
      }
    },

    takeSnapshot() {
      const video = this.$refs.webcamVideo;
      if (!video || !video.videoWidth || !video.videoHeight) return;
      const maxEdge = 1600;
      let w = video.videoWidth;
      let h = video.videoHeight;
      const longest = Math.max(w, h);
      if (longest > maxEdge) {
        const scale = maxEdge / longest;
        w = Math.max(1, Math.round(w * scale));
        h = Math.max(1, Math.round(h * scale));
      }
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.drawImage(video, 0, 0, w, h);
      const dataUrl = canvas.toDataURL("image/jpeg", 0.85);

      if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
      if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
      this.revokeObjectUrl();
      this.webcamDataUrl = dataUrl;
      this.previewUrl = dataUrl;
      this.previewLabel = `Webcam ${w}×${h} px JPEG`;
      this.stopWebcam();
    },

    stopWebcam() {
      if (this.mediaStream) {
        try {
          this.mediaStream.getTracks().forEach((track) => track.stop());
        } catch (_err) {}
        this.mediaStream = null;
      }
      if (this.$refs.webcamVideo) {
        this.$refs.webcamVideo.srcObject = null;
      }
      this.webcamActive = false;
    },

    clearPhoto() {
      this.stopWebcam();
      this.revokeObjectUrl();
      this.previewUrl = "";
      this.previewLabel = "";
      this.webcamDataUrl = "";
      if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
      if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
    },

    destroy() {
      this.stopWebcam();
      this.revokeObjectUrl();
    },
  }));

  // -----------------------------------------------------------------------
  // Dynamic Per-Provider LLM Model Selector & Credential Memory (/admin)
  // -----------------------------------------------------------------------
  Alpine.data("llmProviderConfig", () => ({
    provider: "openai_compatible",
    profiles: {},
    baseUrl: "http://localhost:1234/v1",
    selectedModel: "",
    models: [],
    apiKey: "",
    hasSecretKey: false,
    clearApiKey: false,
    loadingModels: false,
    modelsSource: "",
    modelsMessage: "",
    reqCounter: 0,

    init() {
      try {
        const raw = this.$el.dataset.llmInit;
        if (raw) {
          const parsed = JSON.parse(raw);
          this.provider = parsed.provider || "openai_compatible";
          this.profiles = parsed.profiles || {};
          const activeProf = this.profiles[this.provider] || {};
          this.baseUrl = activeProf.base_url || "http://localhost:1234/v1";
          this.selectedModel = activeProf.model || "";
          const initList = Array.isArray(parsed.initialModels) ? parsed.initialModels : [];
          this.models = initList.length
            ? initList
            : this.selectedModel
              ? [this.selectedModel]
              : [];
          this.apiKey = activeProf.masked_api_key || "";
          this.hasSecretKey = Boolean(activeProf.has_secret_key);
        }
      } catch (_err) {}
      this.fetchModels(false);
    },

    async onProviderChange() {
      const prof = this.profiles[this.provider] || {};
      const restoredModel = prof.model || "";
      this.baseUrl = prof.base_url || this.baseUrl || "http://localhost:1234/v1";
      this.apiKey = prof.masked_api_key || "";
      this.hasSecretKey = Boolean(prof.has_secret_key);
      this.clearApiKey = false;
      this.modelsSource = "";
      this.modelsMessage = "";
      this.models = restoredModel ? [restoredModel] : [];
      this.selectedModel = restoredModel;
      await this.fetchModels(false);
    },

    async fetchModels(preserveCurrentSelection = false) {
      const seq = ++this.reqCounter;
      this.loadingModels = true;
      try {
        const body = {
          provider: this.provider,
          base_url: this.baseUrl,
          api_key: this.apiKey,
        };
        if (preserveCurrentSelection && this.selectedModel) {
          body.preferred_model = this.selectedModel;
        }
        const resp = await fetch("/api/admin/llm/models", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!resp.ok || seq !== this.reqCounter) return;
        const data = await resp.json();
        if (seq !== this.reqCounter) return;

        if (data.profile && typeof data.profile === "object") {
          this.profiles[this.provider] = data.profile;
        }
        const target = data.selected_model || this.selectedModel;
        const nextModels =
          Array.isArray(data.models) && data.models.length
            ? data.models
            : target
              ? [target]
              : [];
        if (target && !nextModels.includes(target)) {
          nextModels.unshift(target);
        }
        this.models = nextModels;
        this.modelsSource = data.source || "";
        this.modelsMessage = data.message || "";
        this.selectedModel = target;
        this.$nextTick(() => {
          this.selectedModel = target;
        });
      } catch (_err) {
        // Keep current options available offline
      } finally {
        if (seq === this.reqCounter) {
          this.loadingModels = false;
        }
      }
    },
  }));

  // -----------------------------------------------------------------------
  // Accessible Reactive Single-Row Admin Tablist Controller (Zero Reload)
  // -----------------------------------------------------------------------
  Alpine.data("adminTabs", (initialTab = "llm", allowedTabs = []) => ({
    activeTab: initialTab,
    allowed: Array.isArray(allowedTabs) && allowedTabs.length
      ? allowedTabs
      : ["llm", "kiosk", "categories", "backup"],

    init() {
      this.syncFromUrl();
      window.addEventListener("popstate", () => this.syncFromUrl());
      window.addEventListener("hashchange", () => this.syncFromUrl());
    },

    syncFromUrl() {
      try {
        const url = new URL(window.location.href);
        const hashTab = (url.hash || "").replace(/^#(?:tab=)?/, "").trim();
        const queryTab = (url.searchParams.get("tab") || "").trim();
        const candidate = hashTab || queryTab;
        if (candidate && this.allowed.includes(candidate)) {
          this.activeTab = candidate;
        }
      } catch (_err) {}
    },

    selectTab(tabKey, focusTab = false) {
      if (!this.allowed.includes(tabKey)) return;
      this.activeTab = tabKey;
      try {
        const url = new URL(window.location.href);
        url.searchParams.set("tab", tabKey);
        url.searchParams.delete("saved");
        url.searchParams.delete("error");
        url.searchParams.delete("merged");
        url.searchParams.delete("backup_created");
        url.searchParams.delete("imported");
        url.searchParams.delete("skipped");
        url.hash = tabKey;
        window.history.replaceState({ tab: tabKey }, "", url.toString());
      } catch (_err) {}

      this.$nextTick(() => {
        const btn = this.$el.querySelector(`[role="tab"][data-tab-key="${tabKey}"]`);
        if (btn) {
          btn.scrollIntoView({ block: "nearest", inline: "nearest" });
          if (focusTab) btn.focus();
        }
      });
    },

    onTabKeydown(event) {
      const tabs = Array.from(this.$el.querySelectorAll('[role="tab"]'));
      if (!tabs.length) return;
      const currentIdx = tabs.findIndex(
        (b) => b.getAttribute("data-tab-key") === this.activeTab
      );
      let nextIdx = -1;
      if (event.key === "ArrowRight") {
        nextIdx = (currentIdx + 1) % tabs.length;
      } else if (event.key === "ArrowLeft") {
        nextIdx = (currentIdx - 1 + tabs.length) % tabs.length;
      } else if (event.key === "Home") {
        nextIdx = 0;
      } else if (event.key === "End") {
        nextIdx = tabs.length - 1;
      }
      if (nextIdx >= 0) {
        event.preventDefault();
        const targetKey = tabs[nextIdx].getAttribute("data-tab-key");
        if (targetKey) this.selectTab(targetKey, true);
      }
    },
  }));
});
