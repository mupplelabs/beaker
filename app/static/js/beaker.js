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
  // In-Browser QR & Barcode Scanner Modal Controller (html5-qrcode)
  // -----------------------------------------------------------------------
  Alpine.data("qrScannerModal", () => ({
    scanning: false,
    manualCode: "",
    statusText: window.beakerT("scanner.status_idle"),
    errorText: "",
    qrInstance: null,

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
  // Offline Part-DB / KiCad Footprint Picker & Live Preview
  // -----------------------------------------------------------------------
  Alpine.data("footprintPicker", (initialId = "", initialImg = "") => ({
    footprintValue: initialId || "",
    previewImageUrl: initialImg || "",
    previewLibrary: "",
    query: "",
    group: "all",
    results: [],
    loading: false,

    init() {
      if (this.footprintValue && !this.previewImageUrl) {
        this.lookupSingle(this.footprintValue);
      }
      window.addEventListener("beaker-apply-value", (ev) => {
        if (ev.detail && ev.detail.value && this.$refs.valueInput) {
          this.$refs.valueInput.value = ev.detail.value;
        }
      });
    },

    async lookupSingle(val) {
      if (!val || !val.trim()) {
        this.previewImageUrl = "";
        this.previewLibrary = "";
        return;
      }
      try {
        const res = await fetch(`/api/footprints/resolve?id=${encodeURIComponent(val.trim())}`);
        if (!res.ok) return;
        const data = await res.json();
        if (data.found && data.footprint) {
          this.previewImageUrl = data.footprint.image_url || "";
          this.previewLibrary = data.footprint.library || "";
        }
      } catch (_e) {
        // Offline / ignore
      }
    },

    async openCatalog() {
      const dlg = this.$refs.fpDialog;
      if (dlg && !dlg.open) {
        dlg.showModal();
      }
      this.query = this.footprintValue.includes(":")
        ? this.footprintValue.split(":")[1]
        : this.footprintValue;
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
      this.footprintValue = fp.id;
      this.previewImageUrl = fp.image_url || "";
      this.previewLibrary = fp.library || "";
      this.closeCatalog();
    },
  }));

  // -----------------------------------------------------------------------
  // Accessible Single-Row Admin Tablist Controller (Roving Tabindex + URL Sync)
  // -----------------------------------------------------------------------
  Alpine.data("adminTabs", (initialTab = "llm") => ({
    activeTab: initialTab,

    init() {
      this.$nextTick(() => {
        this.syncDomPanels(false);
        const panels = this.$el.querySelectorAll('[role="tabpanel"]');
        panels.forEach((panel) => {
          panel.addEventListener("beforematch", () => {
            const tabId = panel.getAttribute("data-tab-key");
            if (tabId) this.selectTab(tabId, false);
          });
        });
      });
    },

    selectTab(tabKey, focusTab = false) {
      this.activeTab = tabKey;
      this.syncDomPanels(focusTab);
      try {
        const url = new URL(window.location.href);
        url.searchParams.set("tab", tabKey);
        window.history.replaceState({}, "", url.toString());
      } catch (_err) {}
    },

    syncDomPanels(focusTab = false) {
      const tabs = Array.from(this.$el.querySelectorAll('[role="tab"]'));
      tabs.forEach((btn) => {
        const isSelected = btn.getAttribute("data-tab-key") === this.activeTab;
        btn.setAttribute("aria-selected", isSelected ? "true" : "false");
        btn.setAttribute("tabindex", isSelected ? "0" : "-1");
        if (isSelected) {
          btn.scrollIntoView({ block: "nearest", inline: "nearest" });
          if (focusTab) btn.focus();
        }
      });

      const panels = Array.from(this.$el.querySelectorAll('[role="tabpanel"]'));
      panels.forEach((panel) => {
        const isSelected = panel.getAttribute("data-tab-key") === this.activeTab;
        if (isSelected) {
          panel.removeAttribute("hidden");
        } else {
          panel.setAttribute("hidden", "until-found");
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
