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

window.beakerIsTypingElement = function beakerIsTypingElement(el) {
  if (!el || !el.tagName) return false;
  const tag = el.tagName.toLowerCase();
  return (
    tag === "input" ||
    tag === "textarea" ||
    tag === "select" ||
    Boolean(el.isContentEditable)
  );
};

window.beakerIsTypingFocused = function beakerIsTypingFocused(evt) {
  const active = typeof document !== "undefined" ? document.activeElement : null;
  return (
    window.beakerIsTypingElement(active) ||
    Boolean(evt && evt.target && window.beakerIsTypingElement(evt.target))
  );
};

window.resolveBeakerThemeState = function resolveBeakerThemeState(requestedMode) {
  const registry = window.BEAKER_THEMES || {};
  const adminDefault = window.BEAKER_DEFAULT_THEME || "system";
  let mode = String(requestedMode || "").trim().toLowerCase();
  if (mode !== "system" && mode !== "light" && mode !== "dark" && !(mode in registry)) {
    mode =
      adminDefault === "system" ||
      adminDefault === "light" ||
      adminDefault === "dark" ||
      adminDefault in registry
        ? adminDefault
        : "system";
  }

  let base = "light";
  let customTheme = null;
  if (mode === "system") {
    const prefersDark =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
    base = prefersDark ? "dark" : "light";
  } else if (mode === "dark") {
    base = "dark";
  } else if (mode === "light") {
    base = "light";
  } else if (registry[mode]) {
    customTheme = registry[mode];
    base = customTheme.base === "dark" ? "dark" : "light";
  }

  const fallbackEntry = registry[base] || {};
  const branding = (customTheme && customTheme.branding) || fallbackEntry.branding || {
    app_logo:
      base === "dark"
        ? "/static/branding/beaker-logo-dark.svg"
        : "/static/branding/beaker-logo-light.svg",
    favicon:
      base === "dark"
        ? "/static/branding/favicon-dark.svg"
        : "/static/branding/favicon-light.svg",
    apple_touch_icon:
      base === "dark"
        ? "/static/branding/apple-touch-icon-dark.png"
        : "/static/branding/apple-touch-icon-light.png",
  };

  const globalErr = String(window.BEAKER_ERROR_BANNER_STYLE || "guru")
    .trim()
    .toLowerCase();
  const errorStyle = globalErr === "standard" ? "standard" : "guru";

  return { mode, base, customTheme, branding, errorStyle };
};

window.generateGuruMeditationCode = function generateGuruMeditationCode() {
  let hex = "";
  if (
    typeof window !== "undefined" &&
    window.crypto &&
    typeof window.crypto.randomUUID === "function"
  ) {
    hex = window.crypto.randomUUID().replace(/-/g, "").toUpperCase();
  } else {
    for (let i = 0; i < 16; i += 1) {
      hex += Math.floor(Math.random() * 16)
        .toString(16)
        .toUpperCase();
    }
  }
  return `${hex.slice(0, 8)}.${hex.slice(8, 16)}`;
};

window.BEAKER_GURU_SYSTEM_BANNER_TYPES = new Set([
  "capture-fallback",
  "llm-test-error",
  "system-error",
]);

window.isBeakerGuruSystemBanner = function isBeakerGuruSystemBanner(el) {
  if (!el || typeof el.getAttribute !== "function") return false;
  const kind = String(el.getAttribute("data-error-banner") || "")
    .trim()
    .toLowerCase();
  return window.BEAKER_GURU_SYSTEM_BANNER_TYPES.has(kind);
};

window.syncGuruMeditationBar = function syncGuruMeditationBar(options = {}) {
  if (typeof document === "undefined") return false;
  const root = document.documentElement;
  const rawStyle =
    options.errorStyle ||
    (root && typeof root.getAttribute === "function" ? root.getAttribute("data-error-style") : "") ||
    "standard";
  const norm = rawStyle === "guru" ? "guru" : "standard";

  const allBanners =
    typeof document.querySelectorAll === "function"
      ? Array.from(document.querySelectorAll("[data-error-banner]")).filter((el) =>
          window.isBeakerGuruSystemBanner(el)
        )
      : [];

  const runtimeErrSig = String(window.__beakerRuntimeGuruErrorId || "").trim();

  if (allBanners.length === 0 && !runtimeErrSig) {
    window.__beakerLastGuruErrorSig = "";
  }

  const activeBanners = allBanners.filter((el) => {
    if (!el) return false;
    if (el.hidden === true) return false;
    let dismissedAttr = null;
    if (typeof el.getAttribute === "function") {
      if (el.getAttribute("hidden") !== null) return false;
      dismissedAttr = el.getAttribute("data-error-dismissed");
      if (dismissedAttr === "true") return false;
    }
    if (dismissedAttr === null && el.style && el.style.display === "none") return false;
    return true;
  });

  const sigParts = activeBanners.map((el) => {
    if (typeof el.getAttribute === "function") {
      return el.getAttribute("data-error-event-id") || el.getAttribute("data-error-banner") || "err";
    }
    return el.id || "err";
  });
  if (runtimeErrSig) {
    sigParts.push(`runtime:${runtimeErrSig}`);
  }
  const eventSig = sigParts.join("|");

  const hasActiveSystemError = activeBanners.length > 0 || Boolean(runtimeErrSig);
  const prevSig = window.__beakerLastGuruErrorSig || "";
  const isNewErrorEvent = Boolean(hasActiveSystemError && eventSig !== prevSig);
  if (hasActiveSystemError) {
    window.__beakerLastGuruErrorSig = eventSig;
  }

  const guruBar =
    typeof document.getElementById === "function"
      ? document.getElementById("guru-meditation-bar")
      : null;

  const shouldShow = norm === "guru" && hasActiveSystemError;
  if (guruBar) {
    if (hasActiveSystemError && (isNewErrorEvent || options.refreshCode === true)) {
      const fresh = window.generateGuruMeditationCode();
      const codeEl =
        (typeof document.getElementById === "function" &&
          document.getElementById("guru-meditation-code")) ||
        (typeof guruBar.querySelector === "function" &&
          guruBar.querySelector("[data-guru-code-line]"));
      if (codeEl) {
        codeEl.textContent = `Guru Meditation #${fresh}`;
      }
    }
    if (shouldShow) {
      guruBar.hidden = false;
      if (typeof guruBar.removeAttribute === "function") {
        guruBar.removeAttribute("hidden");
      }
    } else {
      guruBar.hidden = true;
      if (typeof guruBar.setAttribute === "function") {
        guruBar.setAttribute("hidden", "hidden");
      }
    }
  }
  return shouldShow;
};

window.triggerBeakerSystemError = function triggerBeakerSystemError(_detail = {}) {
  window.__beakerRuntimeGuruErrorId = window.generateGuruMeditationCode();
  return window.syncGuruMeditationBar({ refreshCode: true });
};

window.clearBeakerSystemError = function clearBeakerSystemError() {
  window.__beakerRuntimeGuruErrorId = "";
  return window.syncGuruMeditationBar();
};

window.syncBeakerErrorBanners = function syncBeakerErrorBanners(errorStyle, options = {}) {
  const norm = errorStyle === "guru" ? "guru" : "standard";
  const root = document.documentElement;
  const prevStyle =
    root && typeof root.getAttribute === "function" ? root.getAttribute("data-error-style") : null;
  if (root && typeof root.setAttribute === "function") {
    root.setAttribute("data-error-style", norm);
  }
  const switchedToGuru = norm === "guru" && prevStyle && prevStyle !== "guru";
  if (typeof document !== "undefined" && typeof document.querySelectorAll === "function") {
    const banners = document.querySelectorAll("[data-error-banner]");
    banners.forEach((el) => {
      if (!el || !el.classList) return;
      if (typeof el.classList.toggle === "function") {
        el.classList.toggle("alert-guru-meditation", false);
        el.classList.toggle("alert-banner-amber", true);
      }
    });
  }
  window.syncGuruMeditationBar({
    errorStyle: norm,
    refreshCode: Boolean(options.refreshCode === true || switchedToGuru),
  });
};

window.dismissBeakerAlertBanner = function dismissBeakerAlertBanner(bannerEl) {
  if (!bannerEl) return;
  if (typeof bannerEl.setAttribute === "function") {
    if (bannerEl.hasAttribute && bannerEl.hasAttribute("data-error-banner")) {
      bannerEl.setAttribute("data-error-dismissed", "true");
    }
    bannerEl.setAttribute("hidden", "hidden");
  }
  bannerEl.hidden = true;
  if (bannerEl.style) {
    bannerEl.style.display = "none";
  }
  if (bannerEl.hasAttribute && bannerEl.hasAttribute("data-error-banner")) {
    window.__beakerRuntimeGuruErrorId = "";
  }
  if (typeof window.syncGuruMeditationBar === "function") {
    window.syncGuruMeditationBar();
  }
};

window.enhanceBeakerAlertBanners = function enhanceBeakerAlertBanners(root = document) {
  if (!root || typeof root.querySelectorAll !== "function") return;
  const dismissLabel =
    (typeof window.beakerT === "function" && window.beakerT("nav.review_dismiss_btn")) || "Dismiss";
  const banners = root.querySelectorAll('.alert-banner[role="status"], .alert-banner[role="alert"]');
  banners.forEach((banner) => {
    if (!banner || banner.getAttribute("data-has-close") === "true") return;
    if (banner.getAttribute("data-no-dismiss") === "true") return;
    if (typeof banner.closest === "function" && banner.closest("dialog")) return;
    if (banner.classList && banner.classList.contains("capture-fallback-banner")) return;
    if (banner.querySelector(".alert-banner-close-btn, button, a.btn")) return;

    banner.setAttribute("data-has-close", "true");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn alert-banner-close-btn";
    btn.setAttribute("aria-label", dismissLabel);
    btn.setAttribute("title", dismissLabel);
    btn.innerHTML =
      '<svg class="beaker-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';
    btn.addEventListener("click", () => window.dismissBeakerAlertBanner(banner));
    banner.appendChild(btn);
  });
};

if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  const _runBannerEnhance = (evt) => {
    const scope = (evt && evt.detail && evt.detail.elt) || document;
    window.enhanceBeakerAlertBanners(scope.querySelectorAll ? scope : document);
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => window.enhanceBeakerAlertBanners(document));
  } else {
    window.enhanceBeakerAlertBanners(document);
  }
  document.addEventListener("htmx:afterSwap", _runBannerEnhance);
  document.addEventListener("htmx:afterSettle", _runBannerEnhance);
}

/* =========================================================================
   Global 403 Forbidden Toast & Loading-State Reset (HTMX + Native fetch)
   ========================================================================= */
window.extractBeakerPermissionFromDetail = function extractBeakerPermissionFromDetail(detail) {
  const raw = String(detail || "").trim();
  if (!raw) return "";
  const oneOfMatch = raw.match(/Missing required permission\s*\(one of:\s*([^)]+)\)/i);
  if (oneOfMatch && oneOfMatch[1]) {
    return oneOfMatch[1].trim();
  }
  const singleMatch = raw.match(/Missing required permission:\s*(.+)$/i);
  if (singleMatch && singleMatch[1]) {
    return singleMatch[1].trim();
  }
  return "";
};

window.formatBeakerForbiddenMessage = function formatBeakerForbiddenMessage(detail) {
  const perm = window.extractBeakerPermissionFromDetail(detail);
  if (perm) {
    const tr = window.beakerT("rbac.toast_missing_permission", { permission: perm });
    if (tr && tr !== "rbac.toast_missing_permission") return tr;
    return `Missing permission: ${perm} (read-only access active)`;
  }
  const cleanDetail = String(detail || "").trim();
  if (cleanDetail && cleanDetail.toLowerCase() !== "forbidden") {
    const tr = window.beakerT("rbac.toast_forbidden_detail", { detail: cleanDetail });
    if (tr && tr !== "rbac.toast_forbidden_detail") return tr;
    return `Access denied (403): ${cleanDetail}`;
  }
  const trGen = window.beakerT("rbac.toast_forbidden_generic");
  if (trGen && trGen !== "rbac.toast_forbidden_generic") return trGen;
  return "Access denied (403): read-only access active";
};

window.resetBeakerLoadingStates = function resetBeakerLoadingStates(options = {}) {
  if (typeof document !== "undefined") {
    if (document.body && typeof document.body.dispatchEvent === "function") {
      document.body.dispatchEvent(
        new CustomEvent("beakerAiJobState", {
          detail: { running: false, jobId: "" },
          bubbles: true,
        })
      );
    }
    if (typeof document.querySelectorAll === "function") {
      document.querySelectorAll(".htmx-request").forEach((el) => {
        if (el && el.classList) el.classList.remove("htmx-request");
        if (el && "disabled" in el && el.disabled) el.disabled = false;
      });
      document.querySelectorAll("[data-htmx-disabled], button.is-loading, .is-submitting").forEach((el) => {
        if (el && el.classList) {
          el.classList.remove("is-submitting");
          el.classList.remove("is-loading");
        }
        if (el && typeof el.removeAttribute === "function") {
          el.removeAttribute("data-htmx-disabled");
          el.removeAttribute("disabled");
        }
        if (el && "disabled" in el) {
          el.disabled = false;
        }
      });
      document.querySelectorAll(".capture-dropzone.is-submitting").forEach((el) => {
        if (el && el.classList) el.classList.remove("is-submitting");
      });
    }
  }
  if (options.dispatchForbidden !== false && typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
    window.dispatchEvent(new CustomEvent("beaker:forbidden"));
  }
};

window.showBeakerGlobalErrorBanner = function showBeakerGlobalErrorBanner(opts = {}) {
  if (typeof document === "undefined" || typeof document.getElementById !== "function") return null;
  const slot = document.getElementById("global-error-banner-slot");
  if (!slot || typeof document.createElement !== "function") return null;

  const status = Number(opts.status || 500);
  const errorType = opts.errorType === "client_error" && status < 500 ? "client_error" : "system_error";
  const code = String(opts.code || (errorType === "system_error" ? `HTTP_${status}` : "CLIENT_ERROR"));
  const message = String(opts.message || (errorType === "system_error" ? "System error occurred" : "Request failed"));
  const detail = String(opts.detail || "").trim();
  const ignoreLabel =
    (typeof window.beakerT === "function" && window.beakerT("capture.fallback_ignore_btn")) || "Ignore";

  const banner = document.createElement("div");
  banner.id = "global-error-banner";
  banner.className = `alert-banner ${errorType === "system_error" ? "alert-banner-amber" : "alert-banner-danger"}`;
  banner.setAttribute("role", "alert");
  banner.setAttribute("data-testid", "global-error-banner");
  banner.setAttribute("data-error-banner", errorType === "system_error" ? "system-error" : "client-error");
  banner.setAttribute("data-error-type", errorType);
  banner.setAttribute("data-error-code", code);
  banner.setAttribute("data-error-status", String(status));
  banner.setAttribute("data-error-event-id", `${code}-${status}`);
  banner.setAttribute("data-no-dismiss", "true");

  const content = document.createElement("div");
  content.className = "alert-banner-content";
  const textWrap = document.createElement("div");
  textWrap.className = "alert-banner-text";
  const titleEl = document.createElement("strong");
  titleEl.className = "alert-banner-title";
  titleEl.textContent = `${code} (${status}): ${message}`;
  textWrap.appendChild(titleEl);
  if (detail && detail !== message) {
    const detailEl = document.createElement("span");
    detailEl.className = "alert-banner-detail mono";
    detailEl.textContent = detail;
    textWrap.appendChild(detailEl);
  }
  content.appendChild(textWrap);

  const actions = document.createElement("div");
  actions.className = "alert-banner-actions";
  const ignoreBtn = document.createElement("button");
  ignoreBtn.type = "button";
  ignoreBtn.className = "btn btn-sm";
  ignoreBtn.setAttribute("data-testid", "global-error-ignore-btn");
  ignoreBtn.textContent = ignoreLabel;
  ignoreBtn.addEventListener("click", () => window.ignoreBeakerGlobalError(banner));
  actions.appendChild(ignoreBtn);

  banner.appendChild(content);
  banner.appendChild(actions);
  slot.innerHTML = "";
  slot.appendChild(banner);

  const statusbar = document.getElementById("global-error-statusbar");
  if (statusbar) {
    statusbar.hidden = true;
    if (typeof statusbar.setAttribute === "function") statusbar.setAttribute("hidden", "hidden");
  }
  if (typeof window.syncGuruMeditationBar === "function") {
    window.syncGuruMeditationBar();
  }
  return banner;
};

window.ignoreBeakerGlobalError = function ignoreBeakerGlobalError(bannerEl) {
  if (bannerEl) {
    window.dismissBeakerAlertBanner(bannerEl);
  } else if (typeof document !== "undefined" && typeof document.getElementById === "function") {
    const existing = document.getElementById("global-error-banner");
    if (existing) window.dismissBeakerAlertBanner(existing);
  }
  if (typeof window.clearBeakerSystemError === "function") {
    window.clearBeakerSystemError();
  }
  if (typeof document !== "undefined" && typeof document.getElementById === "function") {
    const statusbar = document.getElementById("global-error-statusbar");
    if (statusbar) {
      statusbar.hidden = false;
      if (typeof statusbar.removeAttribute === "function") statusbar.removeAttribute("hidden");
    }
  }
};

window.restoreBeakerGlobalError = function restoreBeakerGlobalError() {
  if (typeof document === "undefined" || typeof document.getElementById !== "function") return;
  const statusbar = document.getElementById("global-error-statusbar");
  if (statusbar) {
    statusbar.hidden = true;
    if (typeof statusbar.setAttribute === "function") statusbar.setAttribute("hidden", "hidden");
  }
  const banner = document.getElementById("global-error-banner");
  if (banner) {
    banner.hidden = false;
    if (typeof banner.removeAttribute === "function") {
      banner.removeAttribute("hidden");
      banner.removeAttribute("data-error-dismissed");
    }
    if (banner.style) banner.style.display = "";
    const isSys =
      typeof banner.getAttribute === "function" &&
      banner.getAttribute("data-error-type") === "system_error";
    if (isSys && typeof window.triggerBeakerSystemError === "function") {
      window.triggerBeakerSystemError({ source: "restore" });
    }
  }
};

window.showBeakerErrorToast = function showBeakerErrorToast(message, options = {}) {
  if (typeof document === "undefined" || typeof document.createElement !== "function") {
    return null;
  }
  const text = String(message || "").trim();
  if (!text) return null;

  const now = Date.now();
  if (
    window.__beakerLastToastMsg === text &&
    typeof window.__beakerLastToastAt === "number" &&
    now - window.__beakerLastToastAt < 450
  ) {
    return null;
  }
  window.__beakerLastToastMsg = text;
  window.__beakerLastToastAt = now;

  let region =
    typeof document.getElementById === "function"
      ? document.getElementById("beaker-toast-region")
      : null;
  if (!region && document.body) {
    region = document.createElement("div");
    region.id = "beaker-toast-region";
    region.setAttribute("data-testid", "beaker-toast-region");
    region.className = "beaker-toast-region no-print";
    region.setAttribute("aria-live", "assertive");
    region.setAttribute("aria-atomic", "false");
    document.body.appendChild(region);
  }
  if (!region) return null;

  const toast = document.createElement("div");
  toast.className = "beaker-error-toast";
  toast.setAttribute("role", "alert");
  toast.setAttribute("data-testid", "beaker-error-toast");
  toast.setAttribute("data-status", String(options.status || 403));
  if (options.permission) {
    toast.setAttribute("data-permission", String(options.permission));
  }

  const iconWrap = document.createElement("span");
  iconWrap.className = "beaker-error-toast-icon";
  iconWrap.setAttribute("aria-hidden", "true");
  iconWrap.innerHTML =
    '<svg class="beaker-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.95" stroke-linecap="round" stroke-linejoin="round"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg>';

  const body = document.createElement("div");
  body.className = "beaker-error-toast-body";
  body.textContent = text;

  const closeLabel =
    (typeof window.beakerT === "function" && window.beakerT("common.close")) || "Close";
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "btn btn-icon-compact beaker-error-toast-close";
  closeBtn.setAttribute("aria-label", closeLabel);
  closeBtn.setAttribute("title", closeLabel);
  closeBtn.innerHTML =
    '<svg class="beaker-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';

  const removeToast = () => {
    if (toast.parentNode) {
      toast.parentNode.removeChild(toast);
    }
  };
  closeBtn.addEventListener("click", removeToast);

  toast.appendChild(iconWrap);
  toast.appendChild(body);
  toast.appendChild(closeBtn);
  region.appendChild(toast);

  const durationMs = typeof options.durationMs === "number" ? options.durationMs : 7000;
  if (durationMs > 0) {
    setTimeout(removeToast, durationMs);
  }
  return toast;
};

window.showBeakerToast = function showBeakerToast(message, options = {}) {
  if (typeof document === "undefined" || typeof document.createElement !== "function") {
    return null;
  }
  const text = String(message || "").trim();
  if (!text) return null;

  let region =
    typeof document.getElementById === "function"
      ? document.getElementById("beaker-toast-region")
      : null;
  if (!region && document.body) {
    region = document.createElement("div");
    region.id = "beaker-toast-region";
    region.setAttribute("data-testid", "beaker-toast-region");
    region.className = "beaker-toast-region no-print";
    region.setAttribute("aria-live", "polite");
    region.setAttribute("aria-atomic", "false");
    document.body.appendChild(region);
  }
  if (!region) return null;

  const toast = document.createElement("div");
  toast.className = "beaker-info-toast";
  toast.setAttribute("role", "status");
  toast.setAttribute("data-testid", options.testId || "beaker-info-toast");

  const iconWrap = document.createElement("span");
  iconWrap.className = "beaker-info-toast-icon";
  iconWrap.setAttribute("aria-hidden", "true");
  iconWrap.innerHTML =
    '<svg class="beaker-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>';

  const body = document.createElement("div");
  body.className = "beaker-error-toast-body";
  body.textContent = text;

  const removeToast = () => {
    if (toast.parentNode) {
      toast.parentNode.removeChild(toast);
    }
  };
  toast.appendChild(iconWrap);
  toast.appendChild(body);
  region.appendChild(toast);

  const durationMs = typeof options.durationMs === "number" ? options.durationMs : 2400;
  if (durationMs > 0) {
    setTimeout(removeToast, durationMs);
  }
  return toast;
};

window.BeakerShortcuts = (function () {
  let _activeContext = null;
  let _modalEl = null;

  function _tr(key, fallback) {
    if (typeof window.beakerT === "function") {
      const val = window.beakerT(key);
      if (val && val !== key) return val;
    }
    return fallback;
  }

  function _getSections(ctx) {
    const isCabinet = ctx === "cabinet";
    const common = [
      { keys: ["Ctrl/Cmd", "Z"], sep: "+", label: _tr("shortcuts.common_undo", "Undo last box action") },
      { keys: ["←", "→"], sep: "/", label: _tr("shortcuts.common_prev_next", "Previous / next item") },
      isCabinet
        ? { keys: ["Shift", "←/→/↑/↓"], sep: "+", label: _tr("shortcuts.common_nudge_box", "Fine-nudge active box") }
        : { keys: ["Shift+←/→", "[ / ]"], sep: "/", label: _tr("shortcuts.common_cycle_crops", "Cycle crops within group") },
      { keys: ["N"], label: _tr("shortcuts.common_draw_box", "Draw new box") },
      { keys: ["0", "F"], sep: "/", label: _tr("shortcuts.common_fit", "Fit to screen") },
      { keys: ["+", "-"], sep: "/", label: _tr("shortcuts.common_zoom", "Zoom in / out") },
      { keys: ["Space", "Drag"], sep: "+", label: _tr("shortcuts.common_pan", "Hold & drag to pan image") },
    ];
    if (!isCabinet) {
      common.push(
        { keys: ["M"], label: _tr("shortcuts.common_loupe", "Toggle Overview / Marking Loupe") },
        { keys: ["R"], label: _tr("shortcuts.common_rotate", "Rotate active crop 90°") },
        { keys: ["C"], label: _tr("shortcuts.common_contrast", "Toggle contrast / invert filter") }
      );
    }
    common.push(
      { keys: ["Del", "⌫"], sep: "/", label: _tr("shortcuts.common_delete", "Delete active box") },
      { keys: ["Esc"], label: _tr("shortcuts.common_esc", "Cancel tool / close modal / deselect") },
      { keys: ["?"], label: _tr("shortcuts.common_help", "Show / hide this shortcut cheatsheet") }
    );

    const specificMap = {
      review: {
        title: _tr("shortcuts.section_review", "Component Review"),
        rows: [
          { keys: ["S"], label: _tr("shortcuts.review_split", "Split / extract active box") },
          { keys: ["A"], label: _tr("shortcuts.review_ai", "Run AI analysis on crop") },
          { keys: ["I"], label: _tr("shortcuts.review_ignore", "Ignore / include current part") },
          { keys: ["1–9"], label: _tr("shortcuts.review_ocr", "Apply OCR token pill 1–9") },
          { keys: ["Ctrl/Cmd", "Enter"], sep: "+", label: _tr("shortcuts.review_confirm", "Confirm & save parts") },
        ],
      },
      pcb: {
        title: _tr("shortcuts.section_pcb", "PCB Inspector"),
        rows: [
          { keys: ["S"], label: _tr("shortcuts.pcb_extract", "Extract selected part to inventory") },
          { keys: ["A"], label: _tr("shortcuts.pcb_analyze", "Analyze zoom region / board") },
          { keys: ["L"], label: _tr("shortcuts.pcb_layers", "Cycle overlay layers") },
          { keys: ["T"], label: _tr("shortcuts.pcb_trace", "Draw trace / net overlay") },
          { keys: ["Ctrl/Cmd", "S"], sep: "+", label: _tr("shortcuts.pcb_save", "Save analysis") },
        ],
      },
      cabinet: {
        title: _tr("shortcuts.section_cabinet", "Cabinet & Compartments"),
        rows: [
          { keys: ["D", "Ctrl/Cmd+D"], sep: "/", label: _tr("shortcuts.cabinet_duplicate", "Duplicate active compartment box") },
          { keys: ["G"], label: _tr("shortcuts.cabinet_grid", "Open Grid Generator") },
          { keys: ["L"], label: _tr("shortcuts.cabinet_led", "Test Pick-by-Light LED") },
          { keys: ["H"], label: _tr("shortcuts.cabinet_overlay", "Toggle status overlay") },
          { keys: ["P"], label: _tr("shortcuts.cabinet_print", "Print child QR label") },
          { keys: ["Enter"], label: _tr("shortcuts.cabinet_open", "Open compartment dashboard") },
          { keys: ["Ctrl/Cmd", "S"], sep: "+", label: _tr("shortcuts.cabinet_save", "Save compartment layout") },
        ],
      },
    };

    const sections = [{ title: _tr("shortcuts.section_common", "Canvas & Navigation"), rows: common }];
    if (specificMap[ctx]) {
      sections.push(specificMap[ctx]);
    }
    return sections;
  }

  let _escBound = false;
  function _bindEscHandler() {
    if (_escBound || typeof document === "undefined") return;
    _escBound = true;
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && isOpen()) {
        e.preventDefault();
        e.stopPropagation();
        close();
      }
    });
  }

  function _renderModal(ctx) {
    if (typeof document === "undefined") return null;
    _bindEscHandler();
    if (!_modalEl) {
      _modalEl = document.createElement("div");
      _modalEl.id = "beaker-shortcut-cheatsheet-modal";
      _modalEl.className = "beaker-shortcut-backdrop";
      _modalEl.setAttribute("role", "dialog");
      _modalEl.setAttribute("aria-modal", "true");
      _modalEl.setAttribute("data-testid", "shortcut-cheatsheet-modal");
      _modalEl.addEventListener("click", (e) => {
        if (e.target === _modalEl) close();
      });
      document.body.appendChild(_modalEl);
    }

    const sections = _getSections(ctx);
    const title = _tr("shortcuts.modal_title", "Keyboard Shortcuts");
    const subtitle = _tr("shortcuts.modal_subtitle", "Shortcuts available in this canvas view");
    const escHint = _tr("shortcuts.esc_hint", "Esc to close");
    const closeLbl = _tr("common.close", "Close");

    const sectionsHtml = sections
      .map(
        (sec) => `
        <section class="beaker-shortcut-section">
          <h4 class="beaker-shortcut-section-title">${sec.title}</h4>
          <div class="beaker-shortcut-list">
            ${sec.rows
              .map((row) => {
                const sepHtml = `<span class="beaker-kbd-sep">${row.sep || "+"}</span>`;
                const keysHtml = row.keys.map((k) => `<kbd class="beaker-kbd">${k}</kbd>`).join(sepHtml);
                return `
              <div class="beaker-shortcut-row">
                <span class="beaker-shortcut-label">${row.label}</span>
                <span class="beaker-shortcut-keys">${keysHtml}</span>
              </div>`;
              })
              .join("")}
          </div>
        </section>`
      )
      .join("");

    _modalEl.setAttribute("data-context", ctx);
    _modalEl.innerHTML = `
      <div class="beaker-shortcut-card">
        <div class="beaker-shortcut-header">
          <div>
            <h3 class="beaker-shortcut-title">${title}</h3>
            <p class="beaker-shortcut-subtitle">${subtitle}</p>
          </div>
          <div class="beaker-shortcut-header-actions">
            <kbd class="beaker-kbd beaker-shortcut-esc-badge" title="${escHint}">Esc</kbd>
            <button type="button" class="btn btn-icon-compact beaker-shortcut-close-btn" aria-label="${closeLbl}" data-testid="shortcut-cheatsheet-close">
              <svg class="beaker-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>
            </button>
          </div>
        </div>
        <div class="beaker-shortcut-grid">${sectionsHtml}</div>
      </div>`;

    const closeBtn = _modalEl.querySelector(".beaker-shortcut-close-btn");
    if (closeBtn) closeBtn.addEventListener("click", close);
    return _modalEl;
  }

  function open(ctx) {
    _activeContext = ctx || "review";
    const el = _renderModal(_activeContext);
    if (el) el.classList.add("is-open");
  }

  function close() {
    if (_modalEl) _modalEl.classList.remove("is-open");
    _activeContext = null;
  }

  function isOpen() {
    return Boolean(_modalEl && _modalEl.classList.contains("is-open"));
  }

  function toggle(ctx) {
    if (isOpen() && _activeContext === ctx) {
      close();
    } else {
      open(ctx);
    }
  }

  return { open, close, isOpen, toggle };
})();

window.handleBeakerForbiddenResponse = function handleBeakerForbiddenResponse(rawDetail, options = {}) {
  window.resetBeakerLoadingStates();
  const permission = window.extractBeakerPermissionFromDetail(rawDetail);
  const message = window.formatBeakerForbiddenMessage(rawDetail);
  return window.showBeakerErrorToast(message, {
    ...options,
    status: 403,
    detail: rawDetail || "",
    permission,
  });
};

if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  document.addEventListener("htmx:beforeSwap", (ev) => {
    const xhr = ev && ev.detail && ev.detail.xhr;
    if (!xhr) return;
    if (Number(xhr.status || 0) >= 400) {
      const retarget =
        typeof xhr.getResponseHeader === "function" ? xhr.getResponseHeader("HX-Retarget") : "";
      if (retarget === "#global-error-banner-slot") {
        ev.detail.shouldSwap = true;
      }
    }
  });

  document.addEventListener("htmx:responseError", (ev) => {
    window.resetBeakerLoadingStates();
    const xhr = ev && ev.detail && ev.detail.xhr;
    if (!xhr) return;
    const status = Number(xhr.status || 0);
    if (status >= 500) {
      if (typeof window.triggerBeakerSystemError === "function") {
        window.triggerBeakerSystemError({ source: "htmx", status });
      }
      return;
    }
    if (status !== 403) return;
    let detail = "";
    const rawText = typeof xhr.responseText === "string" ? xhr.responseText.trim() : "";
    if (rawText) {
      try {
        const parsed = JSON.parse(rawText);
        if (parsed && typeof parsed.detail === "string") {
          detail = parsed.detail;
        }
      } catch (_jsonErr) {
        if (!rawText.startsWith("<")) {
          detail = rawText;
        }
      }
    }
    if (!detail && typeof xhr.getResponseHeader === "function") {
      detail = xhr.getResponseHeader("X-Error-Detail") || "";
    }
    window.handleBeakerForbiddenResponse(detail, { source: "htmx" });
  });

  document.addEventListener("htmx:sendError", () => {
    window.resetBeakerLoadingStates();
    if (typeof window.triggerBeakerSystemError === "function") {
      window.triggerBeakerSystemError({ source: "htmx", reason: "network-error" });
    }
    if (typeof window.showBeakerGlobalErrorBanner === "function") {
      window.showBeakerGlobalErrorBanner({
        status: 503,
        errorType: "system_error",
        code: "NETWORK_ERROR",
        message: "Network request failed",
        detail: "Unable to reach BEAKER server",
      });
    }
  });

  const _onExplicitSystemError = (ev) => {
    if (typeof window.triggerBeakerSystemError === "function") {
      window.triggerBeakerSystemError((ev && ev.detail) || { source: "system-error" });
    }
  };
  document.addEventListener("system-error", _onExplicitSystemError);
  document.addEventListener("beaker:system-error", _onExplicitSystemError);
  if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
    window.addEventListener("system-error", _onExplicitSystemError);
    window.addEventListener("beaker:system-error", _onExplicitSystemError);
  }
}

if (
  typeof window !== "undefined" &&
  typeof window.fetch === "function" &&
  !window.__beakerFetchWrapped
) {
  const _nativeFetch = window.fetch.bind(window);
  window.__beakerFetchWrapped = true;
  window.fetch = async function beakerFetchInterceptor(input, init) {
    let resp;
    try {
      resp = await _nativeFetch(input, init);
    } catch (err) {
      window.resetBeakerLoadingStates({ dispatchForbidden: false });
      if (!err || err.name !== "AbortError") {
        if (typeof window.triggerBeakerSystemError === "function") {
          window.triggerBeakerSystemError({ source: "fetch", reason: "network-error" });
        }
        if (typeof window.showBeakerGlobalErrorBanner === "function") {
          window.showBeakerGlobalErrorBanner({
            status: 503,
            errorType: "system_error",
            code: "NETWORK_ERROR",
            message: "Network request failed",
            detail: err && err.message ? String(err.message) : "NetworkError",
          });
        }
      }
      throw err;
    }
    if (resp && !resp.ok) {
      const status = Number(resp.status || 0);
      let parsedBody = null;
      try {
        if (typeof resp.clone === "function") {
          const cloned = resp.clone();
          const ct =
            (cloned.headers && typeof cloned.headers.get === "function" && cloned.headers.get("content-type")) ||
            "";
          if (ct.toLowerCase().includes("application/json")) {
            parsedBody = await cloned.json();
          } else {
            const txt = (await cloned.text()).trim();
            if (txt.startsWith("{")) {
              parsedBody = JSON.parse(txt);
            }
          }
        }
      } catch (_err) {}

      if (status >= 500 || (parsedBody && parsedBody.error_type === "system_error")) {
        window.resetBeakerLoadingStates({ dispatchForbidden: false });
        if (typeof window.triggerBeakerSystemError === "function") {
          window.triggerBeakerSystemError({ source: "fetch", status });
        }
        if (typeof window.showBeakerGlobalErrorBanner === "function") {
          window.showBeakerGlobalErrorBanner({
            status: status || 500,
            errorType: "system_error",
            code: (parsedBody && parsedBody.code) || `HTTP_${status || 500}`,
            message: (parsedBody && parsedBody.message) || "System error occurred",
            detail: (parsedBody && parsedBody.detail) || "",
          });
        }
      } else if (status === 403) {
        window.resetBeakerLoadingStates();
        let detail = (parsedBody && typeof parsedBody.detail === "string" && parsedBody.detail) || "";
        if (!detail && resp.headers && typeof resp.headers.get === "function") {
          detail = resp.headers.get("X-Error-Detail") || "";
        }
        window.handleBeakerForbiddenResponse(detail, { source: "fetch" });
      } else {
        window.resetBeakerLoadingStates({ dispatchForbidden: false });
      }
    }
    return resp;
  };
}

window.BEAKER_MAX_AVATAR_BYTES = 2 * 1024 * 1024;
window.BEAKER_MAX_AVATAR_SVG_BYTES = 256 * 1024;
window.BEAKER_ALLOWED_AVATAR_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/jpg",
  "image/pjpeg",
  "image/webp",
  "image/svg+xml",
]);
window.BEAKER_ALLOWED_AVATAR_EXTS = new Set(["png", "jpg", "jpeg", "webp", "svg"]);

window.validateBeakerAvatarFile = function validateBeakerAvatarFile(file, messages = {}) {
  const resolveMsg = (overrideText, i18nKey, fallbackText) => {
    if (overrideText && String(overrideText).trim()) return String(overrideText).trim();
    if (typeof window.beakerT === "function") {
      const tr = window.beakerT(i18nKey);
      if (tr && tr !== i18nKey) return tr;
    }
    return fallbackText;
  };

  if (!file || Number(file.size) <= 0) {
    return {
      ok: false,
      code: "avatar_empty",
      message: resolveMsg(
        messages.empty,
        "profile.error_avatar_empty",
        "Please choose an image or SVG file (PNG, JPEG, WebP, or SVG)."
      ),
    };
  }

  const mime = String(file.type || "")
    .trim()
    .toLowerCase();
  const name = String(file.name || "").trim();
  const dotIdx = name.lastIndexOf(".");
  const ext = dotIdx >= 0 ? name.slice(dotIdx + 1).toLowerCase() : "";

  const genericBinaryMime =
    mime === "application/octet-stream" || mime === "binary/octet-stream";
  const svgXmlFallbackMime =
    ext === "svg" && (mime === "text/xml" || mime === "application/xml" || mime === "text/plain");
  const mimeRejected =
    Boolean(mime) &&
    !genericBinaryMime &&
    !svgXmlFallbackMime &&
    !window.BEAKER_ALLOWED_AVATAR_MIMES.has(mime);
  const extRejected = Boolean(ext) && !window.BEAKER_ALLOWED_AVATAR_EXTS.has(ext);
  const missingBoth = (!mime || genericBinaryMime) && !ext;

  if (mimeRejected || extRejected || missingBoth) {
    return {
      ok: false,
      code: "avatar_invalid_format",
      message: resolveMsg(
        messages.invalidFormat,
        "profile.error_avatar_invalid_format",
        "Unsupported image format. Allowed formats: PNG, JPEG, WebP (max. 2 MB) or SVG (max. 256 KB)."
      ),
    };
  }

  const isSvgFile = ext === "svg" || mime === "image/svg+xml";
  if (isSvgFile && Number(file.size) > window.BEAKER_MAX_AVATAR_SVG_BYTES) {
    return {
      ok: false,
      code: "avatar_svg_too_large",
      message: resolveMsg(
        messages.svgTooLarge,
        "profile.error_avatar_svg_too_large",
        "SVG icon is too large (max. 256 KB). Please upload an SVG file up to 256 KB."
      ),
    };
  }

  if (!isSvgFile && Number(file.size) > window.BEAKER_MAX_AVATAR_BYTES) {
    return {
      ok: false,
      code: "avatar_too_large",
      message: resolveMsg(
        messages.tooLarge,
        "profile.error_avatar_too_large",
        "Image file is too large (max. 2 MB). Please upload a PNG, JPEG, or WebP file up to 2 MB."
      ),
    };
  }

  return { ok: true, code: "", message: "" };
};

window.renderProfileAvatarValidationAlert = function renderProfileAvatarValidationAlert(
  scopeEl,
  message
) {
  const root = scopeEl || (typeof document !== "undefined" ? document : null);
  if (!root || typeof root.querySelector !== "function") return null;

  const savedEl = root.querySelector('[data-testid="profile-identity-saved"]');
  if (savedEl) {
    savedEl.hidden = true;
    if (savedEl.style) savedEl.style.display = "none";
  }

  let errEl = root.querySelector('[data-testid="profile-identity-error"]');
  if (!errEl && typeof document !== "undefined" && typeof document.createElement === "function") {
    errEl = document.createElement("div");
    errEl.className = "alert-banner alert-banner-amber";
    errEl.setAttribute("role", "alert");
    errEl.setAttribute("data-testid", "profile-identity-error");
    const strong = document.createElement("strong");
    strong.style.cssText = "display: inline-flex; align-items: center; gap: 6px;";
    strong.innerHTML =
      '<svg class="beaker-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></svg><span data-profile-error-text></span>';
    errEl.appendChild(strong);
    const cardEl = root.querySelector("#profile-identity-card");
    if (cardEl && cardEl.parentNode) {
      cardEl.parentNode.insertBefore(errEl, cardEl);
    } else if (typeof root.prepend === "function") {
      root.prepend(errEl);
    }
  }

  if (errEl) {
    if (typeof errEl.removeAttribute === "function") {
      errEl.removeAttribute("hidden");
      errEl.removeAttribute("data-error-banner");
    }
    errEl.hidden = false;
    if (errEl.style) errEl.style.display = "";
    const txtNode =
      typeof errEl.querySelector === "function"
        ? errEl.querySelector("[data-profile-error-text]") || errEl.querySelector("span:last-child")
        : null;
    if (txtNode) {
      txtNode.textContent = String(message || "");
    }
    if (typeof window.enhanceBeakerAlertBanners === "function") {
      window.enhanceBeakerAlertBanners(root);
    }
  }
  return errEl;
};

window.handleProfileAvatarFileChange = function handleProfileAvatarFileChange(
  inputEl,
  onPreviewChange
) {
  const f = inputEl && inputEl.files && inputEl.files[0];
  if (!f) return false;

  const ds = (inputEl && inputEl.dataset) || {};
  const check = window.validateBeakerAvatarFile(f, {
    empty: ds.msgEmpty,
    tooLarge: ds.msgTooLarge,
    svgTooLarge: ds.msgSvgTooLarge,
    invalidFormat: ds.msgInvalidFormat,
  });

  const pane =
    (inputEl &&
      typeof inputEl.closest === "function" &&
      (inputEl.closest("#profile-pane-identity") || inputEl.closest("#profile-identity-card")?.parentElement)) ||
    (typeof document !== "undefined" ? document : null);

  if (!check.ok) {
    inputEl.value = "";
    if (typeof onPreviewChange === "function") {
      onPreviewChange("");
    }
    window.renderProfileAvatarValidationAlert(pane, check.message);
    return false;
  }

  if (pane && typeof pane.querySelector === "function") {
    const prevErr = pane.querySelector('[data-testid="profile-identity-error"]');
    if (prevErr) {
      prevErr.hidden = true;
      if (prevErr.style) prevErr.style.display = "none";
    }
  }

  if (typeof FileReader === "function" && typeof onPreviewChange === "function") {
    const reader = new FileReader();
    reader.onload = (ev) => {
      onPreviewChange(String((ev && ev.target && ev.target.result) || ""));
    };
    reader.readAsDataURL(f);
  }

  if (inputEl.form) {
    if (typeof inputEl.form.requestSubmit === "function") {
      inputEl.form.requestSubmit();
    } else if (typeof inputEl.form.submit === "function") {
      inputEl.form.submit();
    }
  }
  return true;
};

window.syncBeakerThemeControls = function syncBeakerThemeControls(activeMode, activeBase) {
  const segBtns = document.querySelectorAll("[data-theme-option]");
  segBtns.forEach((btn) => {
    const opt = btn.getAttribute("data-theme-option");
    const isActive = opt === activeMode;
    btn.classList.toggle("is-active", isActive);
    btn.setAttribute("aria-pressed", isActive ? "true" : "false");
  });

  const customSelect = document.getElementById("topbar-custom-theme-select");
  if (customSelect) {
    const isCustom = activeMode !== "system" && activeMode !== "light" && activeMode !== "dark";
    customSelect.value = isCustom ? activeMode : "";
  }

  const customChips = document.querySelectorAll("[data-custom-theme-id]");
  customChips.forEach((chip) => {
    const cid = chip.getAttribute("data-custom-theme-id");
    const isActive = cid === activeMode;
    chip.classList.toggle("is-active", isActive);
    if (chip.tagName === "BUTTON") {
      chip.setAttribute("aria-pressed", isActive ? "true" : "false");
    }
    const group = chip.closest(".theme-file-chip-group");
    if (group) {
      group.classList.toggle("is-active", isActive);
    }
  });

  const brandImg = document.getElementById("beaker-brand-logo");
  if (brandImg && brandImg.dataset.pendingSrc) {
    brandImg.src = brandImg.dataset.pendingSrc;
    delete brandImg.dataset.pendingSrc;
  } else if (brandImg) {
    const st = window.resolveBeakerThemeState(activeMode);
    if (st.branding && st.branding.app_logo && brandImg.getAttribute("src") !== st.branding.app_logo) {
      brandImg.setAttribute("src", st.branding.app_logo);
    }
    brandImg.dataset.fallbackBase = activeBase;
  }

  // Keep Admin -> Appearance & Themes Row 3 branding paths in sync when switching live
  const stNow = window.resolveBeakerThemeState(activeMode);
  if (stNow && stNow.branding) {
    const syncBrandRow = (imgId, pathId, url) => {
      if (!url) return;
      const imgEl = document.getElementById(imgId);
      const pathEl = document.getElementById(pathId);
      if (imgEl && imgEl.getAttribute("src") !== url) imgEl.setAttribute("src", url);
      if (pathEl) pathEl.textContent = url.split("?")[0];
    };
    syncBrandRow("admin-branding-preview-logo", "admin-branding-path-logo", stNow.branding.app_logo);
    syncBrandRow("admin-branding-preview-favicon", "admin-branding-path-favicon", stNow.branding.favicon);
    syncBrandRow("admin-branding-preview-touch", "admin-branding-path-touch", stNow.branding.apple_touch_icon);
  }
};

window.updateBeakerThemeRegistry = function updateBeakerThemeRegistry(
  nextRegistry,
  nextDefault,
  nextErrorBannerStyle
) {
  if (nextRegistry && typeof nextRegistry === "object") {
    window.BEAKER_THEMES = nextRegistry;
  }
  if (typeof nextDefault === "string" && nextDefault.trim()) {
    window.BEAKER_DEFAULT_THEME = nextDefault.trim().toLowerCase();
  }
  if (typeof nextErrorBannerStyle === "string" && nextErrorBannerStyle.trim()) {
    window.BEAKER_ERROR_BANNER_STYLE =
      nextErrorBannerStyle.trim().toLowerCase() === "standard" ? "standard" : "guru";
  }

  const customWrap = document.getElementById("topbar-custom-theme-wrap");
  const customSelect = document.getElementById("topbar-custom-theme-select");
  if (customSelect && window.BEAKER_THEMES) {
    const customEntries = Object.values(window.BEAKER_THEMES).filter(
      (item) => item && typeof item === "object" && !item.builtin
    );
    const placeholder =
      customSelect.getAttribute("data-placeholder") ||
      (customSelect.options[0] ? customSelect.options[0].textContent : "Custom Themes…");
    customSelect.innerHTML = "";
    const firstOpt = document.createElement("option");
    firstOpt.value = "";
    firstOpt.textContent = placeholder;
    customSelect.appendChild(firstOpt);

    customEntries.forEach((ct) => {
      const opt = document.createElement("option");
      opt.value = ct.id;
      opt.textContent = ct.name || ct.id;
      customSelect.appendChild(opt);
    });

    if (customWrap) {
      customWrap.hidden = customEntries.length === 0;
    }
  }

  const activeMode = document.documentElement.getAttribute("data-theme-mode") || "system";
  if (
    activeMode !== "system" &&
    activeMode !== "light" &&
    activeMode !== "dark" &&
    !(window.BEAKER_THEMES && activeMode in window.BEAKER_THEMES)
  ) {
    window.setBeakerTheme(window.BEAKER_DEFAULT_THEME || "system", { persist: true });
    return;
  }
  const activeBase = document.documentElement.getAttribute("data-theme") || "light";
  const stResolved = window.resolveBeakerThemeState(activeMode);
  window.syncBeakerErrorBanners(stResolved.errorStyle);
  window.syncBeakerThemeControls(activeMode, activeBase);
};

window.previewBeakerCustomTheme = function previewBeakerCustomTheme(themeId) {
  const target = String(themeId || "").trim().toLowerCase();
  if (!target) return null;
  const currentMode = document.documentElement.getAttribute("data-theme-mode") || "system";
  if (currentMode === target) {
    const fallback =
      window.BEAKER_DEFAULT_THEME && window.BEAKER_DEFAULT_THEME !== target
        ? window.BEAKER_DEFAULT_THEME
        : "system";
    return window.setBeakerTheme(fallback, { persist: true });
  }
  return window.setBeakerTheme(target, { persist: true });
};

window.setBeakerTheme = function setBeakerTheme(nextMode, options = {}) {
  const persist = options.persist !== false;
  const state = window.resolveBeakerThemeState(nextMode);
  const root = document.documentElement;
  root.setAttribute("data-theme", state.base);
  root.setAttribute("data-theme-mode", state.mode);
  if (state.customTheme) {
    root.setAttribute("data-custom-theme", state.customTheme.id);
  } else {
    root.removeAttribute("data-custom-theme");
  }
  window.syncBeakerErrorBanners(state.errorStyle);

  const meta = document.querySelector('meta[name="color-scheme"]');
  if (meta) {
    meta.setAttribute("content", state.base);
  }

  let customLink = document.getElementById("beaker-custom-theme-css");
  if (state.customTheme && state.customTheme.css_url) {
    if (!customLink) {
      customLink = document.createElement("link");
      customLink.id = "beaker-custom-theme-css";
      customLink.rel = "stylesheet";
      document.head.appendChild(customLink);
    }
    if (customLink.getAttribute("href") !== state.customTheme.css_url) {
      customLink.setAttribute("href", state.customTheme.css_url);
    }
    customLink.disabled = false;
    customLink.removeAttribute("disabled");
  } else if (customLink) {
    customLink.disabled = true;
    customLink.setAttribute("disabled", "disabled");
    customLink.removeAttribute("href");
  }

  const fav = document.getElementById("beaker-favicon");
  if (fav && state.branding.favicon) {
    fav.setAttribute("href", state.branding.favicon);
  }
  const touch = document.getElementById("beaker-apple-touch-icon");
  if (touch && state.branding.apple_touch_icon) {
    touch.setAttribute("href", state.branding.apple_touch_icon);
  }
  const brandImg = document.getElementById("beaker-brand-logo");
  if (brandImg && state.branding.app_logo) {
    brandImg.setAttribute("src", state.branding.app_logo);
  }

  if (persist) {
    try {
      localStorage.setItem("beaker_theme", state.mode);
    } catch (_err) {
      // Ignore storage block in restricted kiosk browsers
    }
  }

  window.syncBeakerThemeControls(state.mode, state.base);
  document.dispatchEvent(
    new CustomEvent("beaker-theme-changed", {
      detail: {
        mode: state.mode,
        base: state.base,
        customTheme: state.customTheme,
        errorStyle: state.errorStyle,
      },
    }));
  return state;
};

window.toggleBeakerTheme = function toggleBeakerTheme() {
  const currentMode = document.documentElement.getAttribute("data-theme-mode") || "system";
  const order = ["system", "light", "dark"];
  const idx = order.indexOf(currentMode);
  const next = order[(idx + 1) % order.length];
  return window.setBeakerTheme(next, { persist: true });
};

if (typeof window.matchMedia === "function") {
  const mq = window.matchMedia("(prefers-color-scheme: dark)");
  const onOsSchemeChange = () => {
    const activeMode = document.documentElement.getAttribute("data-theme-mode") || "system";
    if (activeMode === "system") {
      window.setBeakerTheme("system", { persist: false });
    }
  };
  if (typeof mq.addEventListener === "function") {
    mq.addEventListener("change", onOsSchemeChange);
  } else if (typeof mq.addListener === "function") {
    mq.addListener(onOsSchemeChange);
  }
}

window.formatBeakerTimestamps = function formatBeakerTimestamps(root) {
  let tzChanged = false;
  const tzSyncEl = document.querySelector("[data-beaker-timezone]");
  if (tzSyncEl) {
    const nextTz = (tzSyncEl.getAttribute("data-beaker-timezone") || "auto").trim() || "auto";
    if (document.documentElement && document.documentElement.getAttribute("data-timezone") !== nextTz) {
      document.documentElement.setAttribute("data-timezone", nextTz);
      tzChanged = true;
    }
    if (window.BEAKER_TIMEZONE !== nextTz) {
      window.BEAKER_TIMEZONE = nextTz;
      tzChanged = true;
    }
  }

  const scope = tzChanged || !root ? document : root;
  const locale = "de-DE";
  const configuredTz = (
    (document.documentElement && document.documentElement.getAttribute("data-timezone")) ||
    window.BEAKER_TIMEZONE ||
    "auto"
  ).trim();
  const useExplicitTz = Boolean(configuredTz && configuredTz.toLowerCase() !== "auto");

  const nodes = [];
  if (scope && typeof scope.matches === "function" && scope.matches("[data-utc], time[datetime]")) {
    nodes.push(scope);
  }
  if (scope && typeof scope.querySelectorAll === "function") {
    scope.querySelectorAll("[data-utc], time[datetime]").forEach((el) => nodes.push(el));
  }

  nodes.forEach((el) => {
    const raw = (el.getAttribute("data-utc") || el.getAttribute("datetime") || "").trim();
    if (!raw) return;
    const dt = new Date(raw);
    if (Number.isNaN(dt.getTime())) return;

    const opts = el.hasAttribute("data-utc-date-only")
      ? { year: "numeric", month: "2-digit", day: "2-digit" }
      : el.hasAttribute("data-utc-time-only")
        ? { hour: "2-digit", minute: "2-digit", hour12: false }
        : el.hasAttribute("data-utc-seconds")
        ? {
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: false,
          }
        : {
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            hour12: false,
          };
    if (useExplicitTz) {
      opts.timeZone = configuredTz;
    }
    try {
      el.textContent = new Intl.DateTimeFormat(locale, opts).format(dt);
    } catch (_tzErr) {
      delete opts.timeZone;
      el.textContent = new Intl.DateTimeFormat(locale, opts).format(dt);
    }
    if (!el.getAttribute("title")) {
      el.setAttribute("title", raw);
    }
  });
};

document.addEventListener("DOMContentLoaded", () => {
  const mode = document.documentElement.getAttribute("data-theme-mode") || "system";
  window.setBeakerTheme(mode, { persist: false });
  window.formatBeakerTimestamps(document);
});

document.addEventListener("htmx:afterSwap", () => {
  const mode =
    (document.documentElement && document.documentElement.getAttribute("data-theme-mode")) ||
    "system";
  const st = window.resolveBeakerThemeState(mode);
  window.syncBeakerErrorBanners(st.errorStyle);
  window.formatBeakerTimestamps(document);
});

document.addEventListener("htmx:afterSettle", () => {
  window.formatBeakerTimestamps(document);
});

window.addEventListener("storage", (event) => {
  if (event.key === "beaker_theme") {
    window.setBeakerTheme(event.newValue || window.BEAKER_DEFAULT_THEME || "system", {
      persist: false,
    });
  }
});

window.beakerInspectorStorageKey = function beakerInspectorStorageKey(userId = "1") {
  return `beaker.captureInspectorState.v1.${String(userId || "1")}`;
};

window.beakerClearCaptureInspectorState = function beakerClearCaptureInspectorState(userId = "1") {
  try {
    localStorage.removeItem(window.beakerInspectorStorageKey(userId));
  } catch (_err) {
    // Ignore restricted storage mode
  }
};

document.addEventListener("beakerInspectorDismissed", (event) => {
  const uid = event && event.detail && event.detail.userId ? event.detail.userId : "1";
  window.beakerClearCaptureInspectorState(uid);
});

window.BEAKER_BBOX_MIN_SIZE = 0.015;

window.beakerClampNormalizedBox = function beakerClampNormalizedBox(
  raw,
  minSize = window.BEAKER_BBOX_MIN_SIZE
) {
  const minDim = Math.max(0.005, Math.min(0.5, Number(minSize) || 0.015));
  const round4 = (v) => Math.round((Number(v) || 0) * 10000) / 10000;
  let x = Math.max(0, Math.min(1 - minDim, Number(raw && raw.x) || 0));
  let y = Math.max(0, Math.min(1 - minDim, Number(raw && raw.y) || 0));
  let w = Math.max(minDim, Math.min(1 - x, Number(raw && raw.w) || minDim));
  let h = Math.max(minDim, Math.min(1 - y, Number(raw && raw.h) || minDim));
  x = round4(x);
  y = round4(y);
  w = Math.max(minDim, round4(w));
  h = Math.max(minDim, round4(h));
  if (x + w > 1) {
    x = Math.max(0, round4(1 - w));
    w = Math.max(minDim, round4(1 - x));
  }
  if (y + h > 1) {
    y = Math.max(0, round4(1 - h));
    h = Math.max(minDim, round4(1 - y));
  }
  return { x, y, w, h };
};

window.beakerPointerDeltaToNormalized = function beakerPointerDeltaToNormalized(
  startClientX,
  startClientY,
  clientX,
  clientY,
  startRect,
  currentRect
) {
  const rect = currentRect && currentRect.width > 0 && currentRect.height > 0 ? currentRect : startRect;
  if (!rect || !rect.width || !rect.height) {
    return { dx: 0, dy: 0 };
  }
  return {
    dx: (Number(clientX) - Number(startClientX)) / rect.width,
    dy: (Number(clientY) - Number(startClientY)) / rect.height,
  };
};

window.beakerComputeBoxTransform = function beakerComputeBoxTransform(
  startBox,
  mode,
  dxNorm,
  dyNorm,
  minSize = window.BEAKER_BBOX_MIN_SIZE
) {
  const minDim = Math.max(0.005, Math.min(0.5, Number(minSize) || 0.015));
  const round4 = (v) => Math.round((Number(v) || 0) * 10000) / 10000;
  const base = window.beakerClampNormalizedBox(startBox, minDim);
  const x0 = base.x;
  const y0 = base.y;
  const x1 = Math.min(1, base.x + base.w);
  const y1 = Math.min(1, base.y + base.h);
  const dx = Number(dxNorm) || 0;
  const dy = Number(dyNorm) || 0;
  const op = String(mode || "move").toLowerCase();

  if (op === "move") {
    const nx = round4(Math.max(0, Math.min(1 - base.w, x0 + dx)));
    const ny = round4(Math.max(0, Math.min(1 - base.h, y0 + dy)));
    const nw = Math.max(minDim, round4(Math.min(1 - nx, base.w)));
    const nh = Math.max(minDim, round4(Math.min(1 - ny, base.h)));
    return { x: nx, y: ny, w: nw, h: nh };
  }

  let nx0 = x0;
  let ny0 = y0;
  let nx1 = x1;
  let ny1 = y1;

  if (op.includes("w")) {
    nx0 = Math.max(0, Math.min(x1 - minDim, x0 + dx));
  } else if (op.includes("e")) {
    nx1 = Math.max(x0 + minDim, Math.min(1, x1 + dx));
  }

  if (op.includes("n")) {
    ny0 = Math.max(0, Math.min(y1 - minDim, y0 + dy));
  } else if (op.includes("s")) {
    ny1 = Math.max(y0 + minDim, Math.min(1, y1 + dy));
  }

  let rx = round4(nx0);
  let ry = round4(ny0);
  const rx1 = round4(nx1);
  const ry1 = round4(ny1);
  let rw = Math.max(minDim, round4(rx1 - rx));
  let rh = Math.max(minDim, round4(ry1 - ry));
  if (rx + rw > 1) {
    if (op.includes("w")) {
      rw = Math.max(minDim, round4(1 - rx));
    } else {
      rx = Math.max(0, round4(1 - rw));
    }
  }
  if (ry + rh > 1) {
    if (op.includes("n")) {
      rh = Math.max(minDim, round4(1 - ry));
    } else {
      ry = Math.max(0, round4(1 - rh));
    }
  }
  return { x: rx, y: ry, w: rw, h: rh };
};

/* ------------------------------------------------------------------------
 * Pick-by-Light auto-off (Module D)
 * Tracks bins lit via HX-Trigger `beakerBinLit` and sends `?b=0` (through
 * POST /hardware/locations/<id>/off) when the originating detail view closes:
 *   - "drawer": Item Detail Drawer closes
 *   - "page":   location detail pane is swapped or the page is left
 * ---------------------------------------------------------------------- */
(function () {
  "use strict";
  if (typeof window === "undefined" || typeof document === "undefined" || !document.addEventListener) return;
  const scopes = { drawer: new Set(), page: new Set() };

  function release(scope) {
    const targets = scope ? [scope] : Object.keys(scopes);
    targets.forEach((key) => {
      const bucket = scopes[key];
      if (!bucket || !bucket.size) return;
      const ids = Array.from(bucket);
      bucket.clear();
      ids.forEach((id) => {
        try {
          fetch(`/hardware/locations/${encodeURIComponent(id)}/off`, {
            method: "POST",
            keepalive: true,
            credentials: "same-origin",
          }).catch(() => {});
        } catch (_err) {}
      });
      try {
        document.dispatchEvent(new CustomEvent("beakerBinOff", { detail: { locationIds: ids } }));
      } catch (_err) {}
    });
  }

  document.addEventListener("beakerBinLit", (ev) => {
    const ids = (ev && ev.detail && ev.detail.locationIds) || [];
    const origin = ev && ev.target && ev.target.closest ? ev.target : null;
    const inDrawer = Boolean(origin && origin.closest("#item-detail-drawer-body"));
    const bucket = inDrawer ? scopes.drawer : scopes.page;
    ids.forEach((id) => bucket.add(String(id)));
  });

  document.addEventListener("htmx:beforeRequest", (ev) => {
    const tgt = ev && ev.detail && ev.detail.target;
    if (tgt && tgt.id === "location-detail-pane") release("page");
  });

  if (typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", () => release());
  }

  window.BeakerPickByLight = { release, scopes };
})();

document.addEventListener("alpine:init", () => {
  // -----------------------------------------------------------------------
  // Adaptive App-Shell Controller (Sidebar, Touch-Kiosk, Omni-Search, Drawers)
  // -----------------------------------------------------------------------
  Alpine.data("appShell", (initialAiRunning = false, initialJobId = "", serverForceKiosk = false) => ({
    sidebarCollapsed: false,
    kioskMode: Boolean(serverForceKiosk),
    inventoryMenuOpen: true,
    toolsDrawerOpen: false,
    assistantDrawerOpen: false,
    assistantExpanded: false,
    activeWorkbenchToolId: "resistor_decoder",
    itemDrawerOpen: false,
    itemDrawerLoading: false,
    activeDrawerItemId: null,
    userMenuOpen: false,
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
        if (this.sidebarCollapsed) {
          document.documentElement.setAttribute("data-sidebar-collapsed", "true");
        } else {
          document.documentElement.removeAttribute("data-sidebar-collapsed");
        }
      } catch (_err) {}

      if (typeof this.$nextTick === "function") {
        this.$nextTick(() => {
          requestAnimationFrame(() => {
            document.documentElement.removeAttribute("data-app-booting");
          });
        });
      } else {
        document.documentElement.removeAttribute("data-app-booting");
      }

      this.applyKioskBodyClass();

      // Pick-by-Light: turn off LEDs lit from the Item Detail Drawer whenever it closes (?b=0)
      if (typeof this.$watch === "function") {
        this.$watch("itemDrawerOpen", (isOpen) => {
          if (!isOpen && window.BeakerPickByLight) window.BeakerPickByLight.release("drawer");
          this.syncDrawerScrollLock();
        });
        this.$watch("toolsDrawerOpen", () => this.syncDrawerScrollLock());
        this.$watch("assistantDrawerOpen", () => this.syncDrawerScrollLock());
        this.$watch("mobileOmniOpen", () => this.syncDrawerScrollLock());
        this.$watch("activeWorkbenchToolId", (toolId) => {
          if (!toolId) return;
          this.$nextTick(() => {
            const tab = document.getElementById(`wb-tab-${toolId}`);
            if (tab && typeof tab.scrollIntoView === "function") {
              tab.scrollIntoView({ inline: "nearest", block: "nearest", behavior: "smooth" });
            }
          });
        });
      }

      window.addEventListener("beaker-close-drawers", () => {
        this.toolsDrawerOpen = false;
        this.assistantDrawerOpen = false;
        this.itemDrawerOpen = false;
        this.userMenuOpen = false;
        this.omniOpen = false;
        this.mobileOmniOpen = false;
      });

      window.addEventListener("beaker-open-assistant", () => {
        this.openAssistantDrawer();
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

      window.addEventListener("beaker:forbidden", () => {
        this.aiJobRunning = false;
        this.aiJobId = "";
        this.itemDrawerLoading = false;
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

    searchOmni(query) {
      const clean = String(query || "").trim();
      if (!clean) return;
      this.omniQuery = clean;
      this.omniOpen = true;
      if (window.innerWidth <= 960) {
        this.mobileOmniOpen = true;
      }
      this.$nextTick(() => {
        const input = document.getElementById("omni-search-input");
        if (input) {
          input.focus();
          input.dispatchEvent(new Event("input", { bubbles: true }));
          if (typeof htmx !== "undefined") {
            htmx.trigger(input, "search");
          }
        }
      });
    },

    applyKioskBodyClass() {
      document.body.classList.toggle("kiosk-mode", Boolean(this.kioskMode));
      const pinBtn =
        typeof document.getElementById === "function"
          ? document.getElementById("topbar-pin-switch-btn")
          : null;
      if (pinBtn) {
        const isCompact = typeof window !== "undefined" && Number(window.innerWidth) < 1024;
        pinBtn.setAttribute("data-kiosk-active", this.kioskMode || isCompact ? "true" : "false");
      }
    },

    toggleSidebar() {
      this.sidebarCollapsed = !this.sidebarCollapsed;
      if (this.sidebarCollapsed) {
        document.documentElement.setAttribute("data-sidebar-collapsed", "true");
      } else {
        document.documentElement.removeAttribute("data-sidebar-collapsed");
      }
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
      this.assistantDrawerOpen = false;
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

    syncDrawerScrollLock() {
      const anyOpen = Boolean(
        this.toolsDrawerOpen ||
        this.assistantDrawerOpen ||
        this.itemDrawerOpen ||
        this.mobileOmniOpen
      );
      document.documentElement.classList.toggle("drawer-open", anyOpen);
      document.body.classList.toggle("drawer-open", anyOpen);
    },

    openToolsDrawer(toolId = null) {
      if (toolId && typeof toolId === "string") {
        this.activeWorkbenchToolId = toolId;
      }
      if (typeof window !== "undefined" && window.innerWidth <= 767) {
        const activeTab = document.getElementById(`wb-tab-${this.activeWorkbenchToolId}`);
        if (activeTab && activeTab.dataset.wbMobile === "false") {
          const fallbackTab = document.querySelector("#workbench-tools-drawer .wb-tool-tab[data-wb-mobile='true']");
          if (fallbackTab && fallbackTab.id && fallbackTab.id.startsWith("wb-tab-")) {
            this.activeWorkbenchToolId = fallbackTab.id.slice("wb-tab-".length);
          }
        }
      }
      this.assistantDrawerOpen = false;
      this.itemDrawerOpen = false;
      this.userMenuOpen = false;
      this.omniOpen = false;
      this.mobileOmniOpen = false;
      this.toolsDrawerOpen = true;
      this.syncDrawerScrollLock();
      if (typeof this.$nextTick === "function") {
        this.$nextTick(() => {
          const drawer = document.getElementById("workbench-tools-drawer");
          if (drawer) {
            drawer.focus({ preventScroll: true });
          }
          const tab = document.getElementById(`wb-tab-${this.activeWorkbenchToolId}`);
          if (tab && typeof tab.scrollIntoView === "function") {
            tab.scrollIntoView({ inline: "nearest", block: "nearest" });
          }
        });
      }
      if (typeof window !== "undefined" && typeof window.beakerEnsureAssistantHistory === "function") {
        window.beakerEnsureAssistantHistory();
      }
    },

    closeToolsDrawer() {
      this.toolsDrawerOpen = false;
    },

    openAssistantDrawer() {
      this.toolsDrawerOpen = false;
      this.itemDrawerOpen = false;
      this.userMenuOpen = false;
      this.omniOpen = false;
      this.mobileOmniOpen = false;
      this.assistantDrawerOpen = true;
      if (typeof window !== "undefined") {
        const dispatchOpened = () => {
          if (typeof window.dispatchEvent === "function") {
            const evt = typeof CustomEvent === "function"
              ? new CustomEvent("beaker-assistant-opened")
              : { type: "beaker-assistant-opened" };
            window.dispatchEvent(evt);
          }
        };
        dispatchOpened();
        if (typeof window.beakerEnsureAssistantHistory === "function") {
          Promise.resolve(window.beakerEnsureAssistantHistory()).then(dispatchOpened);
        }
      }
    },

    toggleAssistantExpanded() {
      this.assistantExpanded = !this.assistantExpanded;
    },

    closeAssistantDrawer() {
      this.assistantDrawerOpen = false;
      sharedAssistantStore.historyDrawerOpen = false;
    },

    async openItemDrawer(itemId) {
      if (!itemId) return;
      this.toolsDrawerOpen = false;
      this.assistantDrawerOpen = false;
      this.userMenuOpen = false;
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
        if (this.toolsDrawerOpen || this.assistantDrawerOpen || this.itemDrawerOpen || this.userMenuOpen || this.omniOpen || this.mobileOmniOpen) {
          this.toolsDrawerOpen = false;
          this.assistantDrawerOpen = false;
          this.itemDrawerOpen = false;
          this.userMenuOpen = false;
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
  // Mobile Inventory Filter Bottom-Sheet Controller (< 768px)
  // -----------------------------------------------------------------------
  Alpine.data("inventoryFilterSheet", (initLoc = "", initCat = "", initLow = false, initClass = "", initRating = "", initQ = "") => ({
    mobileFiltersOpen: false,
    locVal: String(initLoc || ""),
    catVal: String(initCat || ""),
    lowVal: Boolean(initLow),
    clsVal: String(initClass || ""),
    ratingVal: String(initRating || ""),
    qVal: String(initQ || ""),

    clearSearch() {
      this.qVal = "";
      const qEl = document.getElementById("inv-search-q");
      if (qEl) {
        qEl.value = "";
        qEl.focus();
      }
      const formEl = this.$refs.filterForm;
      if (formEl) {
        if (window.htmx) {
          window.htmx.trigger(formEl, "submit");
        } else {
          formEl.requestSubmit();
        }
      }
    },

    activeFilterCount() {
      let c = 0;
      if (this.locVal) c += 1;
      if (this.catVal) c += 1;
      if (this.lowVal) c += 1;
      if (this.clsVal) c += 1;
      if (this.ratingVal) c += 1;
      return c;
    },

    setClassFilter(clsKey) {
      this.clsVal = String(clsKey || "");
      const clsEl = document.getElementById("inv-filter-class");
      if (clsEl) clsEl.value = this.clsVal;
      const formEl = this.$refs.filterForm;
      if (formEl) {
        this.$nextTick(() => {
          if (window.htmx) {
            window.htmx.trigger(formEl, "submit");
          } else {
            formEl.requestSubmit();
          }
        });
      }
    },

    openMobileFilters() {
      this.mobileFiltersOpen = true;
    },

    closeMobileFilters() {
      this.mobileFiltersOpen = false;
    },

    resetMobileFilters() {
      this.locVal = "";
      this.catVal = "";
      this.lowVal = false;
      this.clsVal = "";
      this.ratingVal = "";
      const locEl = document.getElementById("inv-filter-location");
      const catEl = document.getElementById("inv-filter-category");
      const lowEl = document.getElementById("inv-low-only");
      const clsEl = document.getElementById("inv-filter-class");
      const ratEl = document.getElementById("inv-filter-rating");
      if (locEl) locEl.value = "";
      if (catEl) catEl.value = "";
      if (lowEl) lowEl.checked = false;
      if (clsEl) clsEl.value = "";
      if (ratEl) ratEl.value = "";
      window.dispatchEvent(new CustomEvent("beaker-reset-selects"));
      const formEl = this.$refs.filterForm;
      if (formEl) {
        if (window.htmx) {
          window.htmx.trigger(formEl, "submit");
        } else {
          formEl.requestSubmit();
        }
      }
    },

    applyMobileFilters() {
      const formEl = this.$refs.filterForm;
      if (formEl) {
        if (window.htmx) {
          window.htmx.trigger(formEl, "submit");
        } else {
          formEl.requestSubmit();
        }
      }
      this.mobileFiltersOpen = false;
    },
  }));

  // -----------------------------------------------------------------------
  // Reusable Searchable Combobox Controller (All Locations / All Categories)
  // -----------------------------------------------------------------------
  Alpine.data("searchableSelect", (cfg = {}) => {
    const allLabel = String(cfg.allLabel || "All");
    const rawOpts = Array.isArray(cfg.options) ? cfg.options : [];
    const normalizedOpts = [
      { value: "", label: allLabel, search: allLabel.toLowerCase() },
      ...rawOpts.map((o) => {
        const val = String(o.value ?? "");
        const lbl = String(o.label ?? "");
        return { value: val, label: lbl, search: lbl.toLowerCase() };
      }),
    ];
    const initVal = String(cfg.initialValue ?? "");
    return {
      open: false,
      searchQuery: "",
      activeIndex: 0,
      selectedValue: initVal,
      options: normalizedOpts,

      get selectedLabel() {
        const found = this.options.find((o) => o.value === this.selectedValue);
        return found ? found.label : allLabel;
      },

      get filteredOptions() {
        const q = this.searchQuery.trim().toLowerCase();
        if (!q) return this.options;
        const tokens = q.split(/\s+/).filter(Boolean);
        return this.options.filter((o) =>
          tokens.every((tok) => o.search.includes(tok))
        );
      },

      toggle() {
        if (this.open) {
          this.close(false);
        } else {
          this.openPopover();
        }
      },

      openPopover() {
        this.open = true;
        this.searchQuery = "";
        const selIdx = this.options.findIndex((o) => o.value === this.selectedValue);
        this.activeIndex = selIdx >= 0 ? selIdx : 0;
        this.$nextTick(() => {
          const inp = this.$refs.searchInput;
          if (inp) inp.focus();
          this._scrollActiveIntoView();
          const pop = this.$el.querySelector(".ss-popover");
          if (pop && typeof pop.scrollIntoView === "function") {
            pop.scrollIntoView({ block: "nearest", behavior: "smooth" });
          }
        });
      },

      openAndMove(delta) {
        if (!this.open) {
          this.openPopover();
        } else {
          this.moveActive(delta);
        }
      },

      close(restoreFocus = false) {
        if (!this.open) return;
        this.open = false;
        this.searchQuery = "";
        if (restoreFocus) {
          this.$nextTick(() => this.$refs.triggerBtn?.focus());
        }
      },

      moveActive(delta) {
        const list = this.filteredOptions;
        if (!list.length) return;
        const next = (this.activeIndex + delta + list.length) % list.length;
        this.activeIndex = next;
        this.$nextTick(() => this._scrollActiveIntoView());
      },

      _scrollActiveIntoView() {
        const lb = this.$refs.listbox;
        if (!lb) return;
        const activeEl = lb.children[this.activeIndex];
        if (activeEl && typeof activeEl.scrollIntoView === "function") {
          activeEl.scrollIntoView({ block: "nearest" });
        }
      },

      selectActive() {
        const list = this.filteredOptions;
        if (!list.length) return;
        const opt = list[Math.min(this.activeIndex, list.length - 1)];
        if (opt) this.choose(opt);
      },

      choose(opt) {
        const changed = this.selectedValue !== opt.value;
        this.selectedValue = opt.value;
        this.close(true);
        if (changed) {
          this._emitAndSubmit();
        }
      },

      clearSelection(triggerSubmit = true) {
        const changed = this.selectedValue !== "";
        this.selectedValue = "";
        this.open = false;
        this.searchQuery = "";
        if (triggerSubmit && changed) {
          this._emitAndSubmit();
        }
      },

      _emitAndSubmit() {
        this.$dispatch("ss-change", { value: this.selectedValue });
        this.$nextTick(() => {
          const formEl = this.$el.closest("form");
          if (!formEl) return;
          if (window.htmx) {
            window.htmx.trigger(formEl, "submit");
          } else {
            formEl.requestSubmit();
          }
        });
      },
    };
  });

  // -----------------------------------------------------------------------
  // In-Browser QR & Barcode Scanner Modal Controller (BarcodeDetector + WASM)
  // -----------------------------------------------------------------------
  Alpine.data("qrScannerModal", () => ({
    mode: "qr",
    scanning: false,
    manualCode: "",
    statusText: window.beakerT("scanner.status_idle"),
    errorText: "",
    qrInstance: null,

    get modalTitle() {
      return window.beakerT(
        this.mode === "barcode" ? "scanner.modal_title_barcode" : "scanner.modal_title_qr"
      );
    },

    get modalSubtitle() {
      return window.beakerT(
        this.mode === "barcode" ? "scanner.modal_subtitle_barcode" : "scanner.modal_subtitle_qr"
      );
    },

    init() {
      window.addEventListener("open-qr-modal", (event) => this.openModal(event));
    },

    detectDefaultMode() {
      if (window.location && window.location.pathname.startsWith("/items/capture")) {
        const litActive = Boolean(
          document.querySelector('[data-testid="capture-step1-domain-literature"].is-active')
        );
        const filActive = Boolean(
          document.querySelector('[data-testid="capture-step1-domain-filament"].is-active')
        );
        if (litActive || filActive) {
          return "barcode";
        }
      }
      return "qr";
    },

    setMode(nextMode) {
      const normalized = nextMode === "barcode" ? "barcode" : "qr";
      this.mode = normalized;
      this.errorText = "";
      if (this.qrInstance && typeof this.qrInstance.setMode === "function") {
        this.qrInstance.setMode(normalized);
      }
      if (this.scanning) {
        this.statusText = window.beakerT(
          normalized === "barcode" ? "scanner.status_scanning_barcode" : "scanner.status_scanning_qr"
        );
      }
    },

    openModal(event) {
      const requestedMode =
        event && event.detail && (event.detail.mode === "qr" || event.detail.mode === "barcode")
          ? event.detail.mode
          : this.detectDefaultMode();
      this.setMode(requestedMode);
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
      if (!window.BeakerScanner) {
        this.errorText = window.beakerT("scanner.error_camera");
        return;
      }
      try {
        if (!this.qrInstance) {
          this.qrInstance = window.BeakerScanner.createSession("beaker-qr-reader", {
            mode: this.mode,
            onDetected: async (decodedText, format) => {
              await this.handleDetected(decodedText, format);
            },
          });
        } else if (typeof this.qrInstance.setMode === "function") {
          this.qrInstance.setMode(this.mode);
        }
        this.scanning = true;
        this.statusText = window.beakerT(
          this.mode === "barcode" ? "scanner.status_scanning_barcode" : "scanner.status_scanning_qr"
        );
        await this.qrInstance.start();
      } catch (_err) {
        this.scanning = false;
        this.errorText = window.beakerT("scanner.error_camera");
      }
    },

    async handleDetected(decodedText, format) {
      if (
        this.mode === "barcode" &&
        window.location &&
        window.location.pathname.startsWith("/items/capture") &&
        this.detectDefaultMode() === "barcode"
      ) {
        this.statusText = window.beakerT("scanner.status_found", { code: decodedText });
        await this.closeModal();
        window.dispatchEvent(
          new CustomEvent("beaker:scanner-barcode", { detail: { code: decodedText, format } })
        );
        return;
      }
      await this.resolveCode(decodedText);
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
  // Domain capture flows without LLM: shared barcode camera helper
  // -----------------------------------------------------------------------
  const beakerBarcodeCamera = {
    async start(ctx, elementId, onCode) {
      ctx.statusError = false;
      if (!window.BeakerScanner) {
        ctx.statusError = true;
        ctx.statusText = window.beakerT("scanner.error_camera");
        return;
      }
      try {
        ctx.cameraActive = true;
        await ctx.$nextTick();
        ctx._cam = window.BeakerScanner.createSession(elementId, {
          onDetected: async (text) => {
            await beakerBarcodeCamera.stop(ctx);
            await onCode(String(text || "").trim());
          },
        });
        await ctx._cam.start();
      } catch (_err) {
        ctx.cameraActive = false;
        ctx.statusError = true;
        ctx.statusText = window.beakerT("scanner.error_camera");
      }
    },
    async stop(ctx) {
      if (ctx._cam) {
        try { await ctx._cam.stop(); } catch (_e) { /* ignore stop race */ }
      }
      ctx._cam = null;
      ctx.cameraActive = false;
    },
  };

  Alpine.data("filamentCapture", () => ({
    eanInput: "",
    rfidInput: "",
    labelText: "",
    statusText: "",
    statusError: false,
    cameraActive: false,
    nfcSupported: typeof window.NDEFReader !== "undefined",
    _cam: null,
    catalogEnabled: false,
    catalogManufacturers: [],
    catalogManufacturer: "",
    catalogMaterial: "",
    catalogQuery: "",
    catalogResults: [],
    catalogLoading: false,
    catalogSearched: false,
    f: {
      name: "", brand: "", material: "PLA", color_name: "", color_hex: "#888888", diameter_mm: "1.75",
      tare_weight_g: "", gross_weight_g: "", net_weight_g: "", nominal_weight_g: "",
      temp_nozzle: "", temp_bed: "", ean: "", rfid_uid: "",
      catalog_id: "", finish: "", pattern: "", translucent: "", glow: "",
      ams_printer_id: "", ams_slot_index: "", ams_ams_id: "", ams_queue_id: "",
    },

    get hasScaleWeights() {
      return this.f.gross_weight_g !== "" && this.f.tare_weight_g !== "" &&
        !isNaN(parseFloat(this.f.gross_weight_g)) && !isNaN(parseFloat(this.f.tare_weight_g));
    },

    init() {
      this.$watch("f.gross_weight_g", () => this.recalcNet());
      this.$watch("f.tare_weight_g", () => this.recalcNet());
      this.catalogEnabled = !!(this.$el && this.$el.dataset && this.$el.dataset.catalogEnabled === "true");
      if (this.$el && this.$el.dataset && this.$el.dataset.prefill) {
        try {
          const prefill = JSON.parse(this.$el.dataset.prefill);
          if (prefill && typeof prefill === "object") {
            this.applyAttributes(prefill);
          }
        } catch (_err) {}
      }
      if (this.catalogEnabled) {
        this.loadCatalogManufacturers();
      }
      this._onModalBarcode = (event) => {
        const code = event && event.detail ? String(event.detail.code || "").trim() : "";
        const section = this.$el && this.$el.closest('[data-domain-section="filament"]');
        if (code && section && section.style.display !== "none") {
          this.lookupEan(code);
        }
      };
      window.addEventListener("beaker:scanner-barcode", this._onModalBarcode);
    },

    recalcNet() {
      if (this.hasScaleWeights) {
        const net = Math.max(0, parseFloat(this.f.gross_weight_g) - parseFloat(this.f.tare_weight_g));
        this.f.net_weight_g = String(Math.round(net * 10) / 10);
      }
    },

    netLabel() {
      const n = parseFloat(this.f.net_weight_g);
      return isNaN(n) ? "— g" : `${n} g`;
    },

    applyAttributes(attrs) {
      if (!attrs) return 0;
      let n = 0;
      for (const key of Object.keys(this.f)) {
        if (attrs[key] !== undefined && attrs[key] !== null && attrs[key] !== "") {
          this.f[key] = String(attrs[key]);
          n += 1;
        }
      }
      if (attrs.color_hex) this.f.color_hex = String(attrs.color_hex).slice(0, 7).toLowerCase();
      this.recalcNet();
      return n;
    },

    setStatus(text, isError = false) {
      this.statusText = text;
      this.statusError = isError;
    },

    async lookupEan(code) {
      const raw = String(code || this.eanInput || "").trim();
      if (!raw) return;
      this.eanInput = raw;
      try {
        const resp = await fetch(`/api/v1/filament/ean/${encodeURIComponent(raw)}?hint=${encodeURIComponent(this.labelText || "")}`);
        const data = await resp.json();
        if (!data.valid) {
          this.setStatus(window.beakerT("plugins.filament.capture.ean_invalid"), true);
          return;
        }
        this.applyAttributes(data.attributes);
        this.f.ean = data.ean;
        const isCatalogHit = ["local_db", "local_cache", "openfilamentdb", "spoolman_community"].includes(data.source);
        const baseStatus = window.beakerT(
          isCatalogHit ? "plugins.filament.capture.ean_found" : "plugins.filament.capture.ean_unknown"
        );
        const sourceList = Array.isArray(data.sources) && data.sources.length ? data.sources.join(" + ") : (data.source || "");
        this.setStatus(isCatalogHit && sourceList ? `${baseStatus} (${sourceList})` : baseStatus);
      } catch (_err) {
        this.setStatus(window.beakerT("plugins.filament.capture.lookup_failed"), true);
      }
    },

    async parseRfid(payload, uid = "") {
      const body = uid ? { uid: uid, blocks: null } : payload;
      if (!body || (typeof body === "string" && !body.trim())) return;
      try {
        const resp = await fetch("/api/v1/filament/rfid/parse", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ payload: body }),
        });
        const data = await resp.json();
        if (data.format === "unknown") {
          this.setStatus(window.beakerT("plugins.filament.capture.rfid_unknown"), true);
          return;
        }
        this.applyAttributes(data.attributes);
        this.setStatus(window.beakerT("plugins.filament.capture.rfid_found", { format: data.format }));
      } catch (_err) {
        this.setStatus(window.beakerT("plugins.filament.capture.lookup_failed"), true);
      }
    },

    async scanNfc() {
      if (!this.nfcSupported) return;
      try {
        const reader = new window.NDEFReader();
        await reader.scan();
        this.setStatus(window.beakerT("plugins.filament.capture.nfc_waiting"));
        reader.onreading = async (event) => {
          const uid = String(event.serialNumber || "").replace(/[^0-9a-f]/gi, "");
          const dec = new TextDecoder();
          for (const rec of event.message.records || []) {
            if (rec.data && ["text", "mime", "unknown"].includes(rec.recordType)) {
              const text = dec.decode(rec.data);
              if (text.includes("{")) {
                await this.parseRfid(text);
                if (uid) this.f.rfid_uid = uid.toUpperCase();
                return;
              }
            }
          }
          if (uid) {
            this.rfidInput = uid;
            await this.parseRfid(uid);
          }
        };
      } catch (_err) {
        this.setStatus(window.beakerT("plugins.filament.capture.nfc_failed"), true);
      }
    },

    async parseLabelText() {
      if (!this.labelText.trim()) return;
      try {
        const resp = await fetch(`/api/v1/filament/parse-text?text=${encodeURIComponent(this.labelText)}`);
        const data = await resp.json();
        const n = this.applyAttributes(data.attributes);
        this.setStatus(window.beakerT("plugins.filament.capture.label_parsed", { count: n }));
      } catch (_err) {
        this.setStatus(window.beakerT("plugins.filament.capture.lookup_failed"), true);
      }
    },

    async toggleCamera() {
      if (this.cameraActive) return beakerBarcodeCamera.stop(this);
      return beakerBarcodeCamera.start(this, "filament-barcode-reader", (code) => this.lookupEan(code));
    },

    catalogSwatch(item) {
      const hex = (item && item.color_hex) || (item && Array.isArray(item.color_hexes) && item.color_hexes[0]) || "";
      const clean = String(hex).replace(/^#/, "").trim();
      return /^[0-9a-fA-F]{6}$/.test(clean) ? `#${clean}` : "#888888";
    },

    async loadCatalogManufacturers() {
      try {
        const resp = await fetch("/api/plugins/filament/catalog/manufacturers");
        if (!resp.ok) return;
        const data = await resp.json();
        this.catalogManufacturers = Array.isArray(data.manufacturers) ? data.manufacturers : [];
      } catch (_err) {
        this.catalogManufacturers = [];
      }
    },

    async searchCatalog() {
      if (!this.catalogEnabled) return;
      if (!this.catalogManufacturer && !this.catalogMaterial && !this.catalogQuery.trim()) {
        this.catalogResults = [];
        this.catalogSearched = false;
        return;
      }
      this.catalogLoading = true;
      try {
        const params = new URLSearchParams();
        if (this.catalogManufacturer) params.set("manufacturer", this.catalogManufacturer);
        if (this.catalogMaterial) params.set("material", this.catalogMaterial);
        if (this.catalogQuery.trim()) params.set("q", this.catalogQuery.trim());
        const resp = await fetch(`/api/plugins/filament/catalog/search?${params.toString()}`);
        if (!resp.ok) return;
        const data = await resp.json();
        this.catalogResults = Array.isArray(data.items) ? data.items : [];
        this.catalogSearched = true;
      } catch (_err) {
        this.catalogResults = [];
      } finally {
        this.catalogLoading = false;
      }
    },

    _normalizeCatalogMaterial(raw) {
      const low = String(raw || "").toLowerCase().replace(/[^a-z0-9]/g, "");
      if (low.startsWith("petg") || low === "pet") return "PETG";
      if ((low.startsWith("pa") || low.startsWith("nylon")) && !low.startsWith("pla")) return "PA";
      for (const m of ["PLA", "ASA", "ABS", "TPU", "PC"]) {
        if (low.startsWith(m.toLowerCase())) return m;
      }
      if (low.startsWith("tpe")) return "TPU";
      return "PLA";
    },

    selectCatalogSpool(item) {
      if (!item) return;
      if (item.manufacturer) this.f.brand = String(item.manufacturer);
      if (item.material) this.f.material = this._normalizeCatalogMaterial(item.material);
      if (item.name) this.f.color_name = String(item.name);
      const rawHex = item.color_hex || (Array.isArray(item.color_hexes) && item.color_hexes.length > 0 ? item.color_hexes[0] : "");
      if (rawHex) {
        const clean = String(rawHex).replace(/^#/, "").slice(0, 6);
        if (/^[0-9a-fA-F]{6}$/.test(clean)) this.f.color_hex = `#${clean}`.toLowerCase();
      }
      if (item.diameter !== null && item.diameter !== undefined) {
        this.f.diameter_mm = String(item.diameter);
      }
      if (item.spool_weight !== null && item.spool_weight !== undefined) {
        this.f.tare_weight_g = String(item.spool_weight);
      }
      if (item.extruder_temp !== null && item.extruder_temp !== undefined) {
        this.f.temp_nozzle = String(item.extruder_temp);
      }
      if (item.bed_temp !== null && item.bed_temp !== undefined) {
        this.f.temp_bed = String(item.bed_temp);
      }
      if (item.weight !== null && item.weight !== undefined) {
        this.f.nominal_weight_g = String(item.weight);
        if (!this.hasScaleWeights) this.f.net_weight_g = String(item.weight);
      }
      const rawId = String(item.id || "").trim();
      this.f.catalog_id = rawId ? (rawId.startsWith("ofd_") ? rawId : `ofd_${rawId}`) : "";
      this.f.finish = item.finish ? String(item.finish) : "";
      this.f.pattern = item.pattern ? String(item.pattern) : "";
      this.f.translucent = item.translucent === true ? "true" : (item.translucent === false ? "false" : "");
      this.f.glow = item.glow === true ? "true" : (item.glow === false ? "false" : "");
      this.recalcNet();
      this.catalogResults = [];
      this.catalogSearched = false;
      this.setStatus(window.beakerT("plugins.filament.capture.catalog_applied", { name: item.name || item.manufacturer || "" }));
    },

    destroy() {
      if (this._onModalBarcode) {
        window.removeEventListener("beaker:scanner-barcode", this._onModalBarcode);
        this._onModalBarcode = null;
      }
      if (this._coverObjectUrl) {
        URL.revokeObjectURL(this._coverObjectUrl);
        this._coverObjectUrl = null;
      }
      beakerBarcodeCamera.stop(this);
    },
  }));

  Alpine.data("literatureCapture", () => ({
    isbnInput: "",
    statusText: "",
    statusError: false,
    loading: false,
    found: false,
    manualOpen: false,
    cameraActive: false,
    bypassCache: false,
    _cam: null,
    _coverObjectUrl: null,
    coverPasteStatus: "",
    _defaultCategoryId: "",
    b: { title: "", author: "", publisher: "", year: "", pages: "", language: "", isbn: "", cover_path: "", cover_url: "", category_id: "", tags: "", short_description: "", summary: "", toc_url: "" },

    init() {
      this._defaultCategoryId = (this.$el && this.$el.dataset && this.$el.dataset.defaultCategoryId) ? String(this.$el.dataset.defaultCategoryId) : "";
      if (this._defaultCategoryId && !this.b.category_id) {
        this.b.category_id = this._defaultCategoryId;
      }
      this._onModalBarcode = (event) => {
        const code = event && event.detail ? String(event.detail.code || "").trim() : "";
        const section = this.$el && this.$el.closest('[data-domain-section="literature"]');
        if (code && section && section.style.display !== "none") {
          this.lookupIsbn(code);
        }
      };
      window.addEventListener("beaker:scanner-barcode", this._onModalBarcode);
    },

    _setCoverFile(file) {
      if (!file) return;
      if (this._coverObjectUrl) {
        URL.revokeObjectURL(this._coverObjectUrl);
        this._coverObjectUrl = null;
      }
      if (this.$refs.coverFileInput && typeof DataTransfer !== "undefined") {
        const dt = new DataTransfer();
        dt.items.add(file);
        this.$refs.coverFileInput.files = dt.files;
      }
      this._coverObjectUrl = URL.createObjectURL(file);
      this.b.cover_url = this._coverObjectUrl;
      this.b.cover_path = "";
      this.coverPasteStatus = file.name || "Cover";
    },

    onCoverFileChange(event) {
      const file = event && event.target && event.target.files ? event.target.files[0] : null;
      if (file) this._setCoverFile(file);
    },

    onCoverPaste(event) {
      const cd = event && event.clipboardData;
      if (!cd) return;
      const items = Array.from(cd.items || []);
      const imgItem = items.find((it) => it.type && it.type.startsWith("image/"));
      if (!imgItem) return;
      const blob = imgItem.getAsFile();
      if (!blob) return;
      event.preventDefault();
      const ext = (blob.type.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
      const file = new File([blob], `cover-paste.${ext}`, { type: blob.type || "image/png" });
      this._setCoverFile(file);
    },

    async pasteCoverFromClipboard() {
      if (!navigator.clipboard || !navigator.clipboard.read) {
        this.coverPasteStatus = window.beakerT("plugins.literature.capture.cover_paste_hint");
        return;
      }
      try {
        const items = await navigator.clipboard.read();
        for (const item of items) {
          const imgType = (item.types || []).find((t) => t.startsWith("image/"));
          if (imgType) {
            const blob = await item.getType(imgType);
            const ext = (imgType.split("/")[1] || "png").replace(/[^a-z0-9]/gi, "") || "png";
            const file = new File([blob], `cover-paste.${ext}`, { type: imgType });
            this._setCoverFile(file);
            return;
          }
        }
        this.coverPasteStatus = window.beakerT("plugins.literature.capture.cover_paste_empty");
      } catch (_err) {
        this.coverPasteStatus = window.beakerT("plugins.literature.capture.cover_paste_hint");
      }
    },

    async lookupIsbn(code, opts = {}) {
      const raw = String(code || this.isbnInput || "").trim();
      if (!raw) return;
      this.isbnInput = raw;
      this.loading = true;
      this.statusError = false;
      this.statusText = "";
      this.coverPasteStatus = "";
      if (this._coverObjectUrl) {
        URL.revokeObjectURL(this._coverObjectUrl);
        this._coverObjectUrl = null;
      }
      if (this.$refs.coverFileInput) this.$refs.coverFileInput.value = "";
      try {
        const shouldRefresh = Boolean((opts && opts.refresh) || this.bypassCache);
        const qs = shouldRefresh ? "?refresh=true" : "";
        const resp = await fetch(`/api/v1/literature/isbn/${encodeURIComponent(raw)}${qs}`, { cache: "no-store" });
        if (resp.status === 422) {
          this.statusError = true;
          this.statusText = window.beakerT("plugins.literature.capture.isbn_invalid");
          return;
        }
        if (!resp.ok) {
          this.found = false;
          this.manualOpen = true;
          this.b.isbn = raw.replace(/[^0-9Xx]/g, "");
          this.statusError = true;
          this.statusText = window.beakerT("plugins.literature.isbn_not_found");
          return;
        }
        const data = await resp.json();
        const a = data.attributes || {};
        this.b = {
          title: data.title || "",
          author: a.author || "",
          publisher: a.publisher || "",
          year: a.year || "",
          pages: a.pages ? String(a.pages) : "",
          language: a.language || "",
          isbn: data.isbn || "",
          cover_path: data.cover_path || "",
          cover_url: data.cover_local_url || "",
          category_id: data.category_id ? String(data.category_id) : this._defaultCategoryId,
          tags: Array.isArray(a.tags) ? a.tags.join(", ") : (a.tags || ""),
          short_description: a.short_description || data.short_description || "",
          summary: a.summary || data.summary || "",
          toc_url: a.toc_url || data.toc_url || "",
        };
        this.found = true;
        this.statusText = window.beakerT("plugins.literature.capture.found", { source: data.source || "" });
      } catch (_err) {
        this.statusError = true;
        this.statusText = window.beakerT("plugins.filament.capture.lookup_failed");
      } finally {
        this.loading = false;
      }
    },

    async toggleCamera() {
      if (this.cameraActive) return beakerBarcodeCamera.stop(this);
      return beakerBarcodeCamera.start(this, "literature-barcode-reader", (code) => this.lookupIsbn(code));
    },

    destroy() {
      if (this._onModalBarcode) {
        window.removeEventListener("beaker:scanner-barcode", this._onModalBarcode);
        this._onModalBarcode = null;
      }
      if (this._coverObjectUrl) {
        URL.revokeObjectURL(this._coverObjectUrl);
        this._coverObjectUrl = null;
      }
      beakerBarcodeCamera.stop(this);
    },
  }));

  // -----------------------------------------------------------------------
  // Reusable PartLens Bounding-Box Spotlight, Crosshair & Zoom-to-Box Stage
  // -----------------------------------------------------------------------
  Alpine.data("bboxPhotoStage", () => ({
    hoveredBox: null,
    spotlightRect: { x: 0, y: 0, w: 0, h: 0 },
    crosshairVisible: false,
    crosshairX: 500,
    crosshairY: 500,
    inspectorMode: false,
    stageMode: "capture",
    inspectorDynamicReady: false,
    boxes: [],
    zoomScale: 1,
    minZoom: 1,
    maxZoom: 8,
    panX: 0,
    panY: 0,
    focusedBoxIdx: null,
    groupCursorMap: {},
    isAnimatingZoom: false,
    isPanning: false,
    suppressNextClick: false,
    activePointers: null,
    dragStart: null,
    pinchStart: null,
    animTimer: null,
    drawDraft: null,
    boxTransform: null,
    pendingViewport: null,
    spacePressed: false,

    init() {
      this.activePointers = new Map();
      this.inspectorMode = this.$el.dataset.inspectorMode === "true";
      this.stageMode = this.$el.dataset.stageMode || "capture";
      try {
        const rawBoxes = this.$el.dataset.boxes;
        if (rawBoxes) {
          const parsed = JSON.parse(rawBoxes);
          if (Array.isArray(parsed)) {
            this.boxes = parsed;
          }
        }
      } catch (_err) {
        this.boxes = [];
      }
      if (this.inspectorMode) {
        if (this.$refs.stageImg) {
          this.$refs.stageImg.addEventListener("load", () => {
            this.$nextTick(() => this.tryApplyPendingViewport());
          });
        }
        this.$nextTick(() => {
          this.inspectorDynamicReady = true;
          this.tryApplyPendingViewport();
        });
      }
    },

    notifyInspectorViewport() {
      const vp = this.$refs && this.$refs.viewportEl;
      if (vp) {
        if (vp.scrollTop) vp.scrollTop = 0;
        if (vp.scrollLeft) vp.scrollLeft = 0;
      }
      if (!this.inspectorMode || typeof this.onStageViewportChange !== "function") return;
      const { w, h } = this.baseDimensions();
      const s = Number(this.zoomScale) || 1;
      const hasPan = Math.abs(Number(this.panX) || 0) > 0.5 || Math.abs(Number(this.panY) || 0) > 0.5;
      const panRatioX = w > 0 && (s > 1.005 || hasPan) ? (Number(this.panX) || 0) / w : 0;
      const panRatioY = h > 0 && (s > 1.005 || hasPan) ? (Number(this.panY) || 0) / h : 0;
      this.onStageViewportChange({
        zoomScale: s,
        panRatioX,
        panRatioY,
        focusedBoxIdx: this.focusedBoxIdx,
        groupCursorMap: { ...(this.groupCursorMap || {}) },
      });
    },

    onStageKeydown(event) {
      if (!event || (event.code !== "Space" && event.key !== " ")) return;
      if (window.beakerIsTypingFocused(event)) {
        return;
      }
      const tag = event.target && event.target.tagName ? event.target.tagName.toLowerCase() : "";
      if (!this.spacePressed) {
        this.spacePressed = true;
      }
      if (tag !== "button") {
        event.preventDefault();
      }
    },

    onStageKeyup(event) {
      if (!event || event.code === "Space" || event.key === " ") {
        this.spacePressed = false;
      }
    },

    onRestoreStageViewport(vp) {
      if (!this.inspectorMode || !vp || typeof vp !== "object") return;
      this.pendingViewport = vp;
      this.tryApplyPendingViewport();
    },

    tryApplyPendingViewport() {
      const vp = this.pendingViewport;
      if (!vp) return;
      if (vp.groupCursorMap && typeof vp.groupCursorMap === "object") {
        this.groupCursorMap = { ...vp.groupCursorMap };
      }
      const scale = Math.max(this.minZoom, Math.min(this.maxZoom, Number(vp.zoomScale) || 1));
      const hasSavedPan =
        Math.abs(Number(vp.panRatioX) || 0) > 0.001 || Math.abs(Number(vp.panRatioY) || 0) > 0.001;
      if (scale <= 1.005 && !hasSavedPan) {
        this.zoomScale = 1;
        this.panX = 0;
        this.panY = 0;
        this.focusedBoxIdx = null;
        this.pendingViewport = null;
        return;
      }
      const { w, h } = this.baseDimensions();
      if (!w || !h) {
        // Stage is hidden (e.g. Loupe tab active) or image still loading; keep queued
        return;
      }
      const rawPanX = (Number(vp.panRatioX) || 0) * w;
      const rawPanY = (Number(vp.panRatioY) || 0) * h;
      const clamped = this.clampPan(rawPanX, rawPanY, scale);
      this.zoomScale = scale;
      this.panX = clamped.x;
      this.panY = clamped.y;
      this.focusedBoxIdx = typeof vp.focusedBoxIdx === "number" ? vp.focusedBoxIdx : null;
      this.pendingViewport = null;
      this.notifyInspectorViewport();
    },

    stageTransformStyle() {
      const s = Number(this.zoomScale) || 1;
      const x = Math.round((Number(this.panX) || 0) * 100) / 100;
      const y = Math.round((Number(this.panY) || 0) * 100) / 100;
      if (this.stageMode === "pcb_inspector") {
        const rot = (((Number(this.rotationDeg) || 0) % 360) + 360) % 360;
        const rotPart = rot !== 0 ? ` rotate(${rot}deg)` : "";
        return `transform: translate(${x}px, ${y}px) scale(${s.toFixed(4)})${rotPart}; --bbox-zoom: ${s.toFixed(4)};`;
      }
      return `transform: translate(${x}px, ${y}px) scale(${s.toFixed(4)}); --bbox-zoom: ${s.toFixed(4)};`;
    },

    tagTransform(bx, tagY) {
      const inv = Math.max(0.2, Math.min(1, 1 / (Number(this.zoomScale) || 1)));
      return `translate(${bx}, ${tagY}) scale(${inv.toFixed(4)})`;
    },

    triggerZoomTransition() {
      this.isAnimatingZoom = true;
      if (this.animTimer) clearTimeout(this.animTimer);
      this.animTimer = setTimeout(() => {
        this.isAnimatingZoom = false;
      }, 240);
    },

    baseDimensions() {
      const stage = this.$refs.stageEl;
      if (!stage) return { w: 0, h: 0 };
      return {
        w: stage.offsetWidth || 0,
        h: stage.offsetHeight || 0,
      };
    },

    viewportDimensions() {
      const vp = this.$refs.viewportEl;
      const { w, h } = this.baseDimensions();
      if (!vp) return { vw: w, vh: h };
      return {
        vw: vp.clientWidth || vp.offsetWidth || w,
        vh: vp.clientHeight || vp.offsetHeight || h,
      };
    },

    clampPan(nx, ny, scale) {
      const { w, h } = this.baseDimensions();
      if (!w || !h) {
        return { x: 0, y: 0 };
      }
      const effScale = Math.max(1, Number(scale) || 1);
      const maxPanX = w * effScale * 0.5;
      const maxPanY = h * effScale * 0.5;
      return {
        x: Math.max(-maxPanX, Math.min(maxPanX, Number(nx) || 0)),
        y: Math.max(-maxPanY, Math.min(maxPanY, Number(ny) || 0)),
      };
    },

    zoomAboutPoint(targetScale, px, py, animate = false) {
      const { w, h } = this.baseDimensions();
      if (!w || !h) return;
      const { vw, vh } = this.viewportDimensions();
      const oldScale = this.zoomScale || 1;
      const nextScale = Math.max(this.minZoom, Math.min(this.maxZoom, targetScale));
      if (nextScale <= 1.005) {
        if (animate) this.triggerZoomTransition();
        this.zoomScale = 1;
        this.panX = 0;
        this.panY = 0;
        this.focusedBoxIdx = null;
        this.notifyInspectorViewport();
        return;
      }
      const relX = px - vw / 2;
      const relY = py - vh / 2;
      const rawPanX = relX - ((relX - this.panX) / oldScale) * nextScale;
      const rawPanY = relY - ((relY - this.panY) / oldScale) * nextScale;
      const clamped = this.clampPan(rawPanX, rawPanY, nextScale);
      if (animate) this.triggerZoomTransition();
      this.zoomScale = nextScale;
      this.panX = clamped.x;
      this.panY = clamped.y;
      this.notifyInspectorViewport();
    },

    stepZoom(direction) {
      const { vw, vh } = this.viewportDimensions();
      const factor = direction > 0 ? 1.45 : 1 / 1.45;
      this.focusedBoxIdx = null;
      this.zoomAboutPoint(this.zoomScale * factor, vw / 2, vh / 2, true);
    },

    resetZoom() {
      this.triggerZoomTransition();
      this.zoomScale = 1;
      this.panX = 0;
      this.panY = 0;
      this.focusedBoxIdx = null;
      this.pendingViewport = null;
      this.notifyInspectorViewport();
    },

    boxesForGroup(groupNum) {
      const g = Math.max(1, Number(groupNum) || 1);
      const matched = this.boxes.filter((b) => Number(b.group) === g);
      return matched.length ? matched : this.boxes.slice(0, 1);
    },

    groupBoxCount(groupNum) {
      const g = Math.max(1, Number(groupNum) || 1);
      return this.boxes.filter((b) => Number(b.group) === g).length;
    },

    groupBoxLabel(groupNum) {
      const g = Math.max(1, Number(groupNum) || 1);
      const list = this.boxes.filter((b) => Number(b.group) === g);
      const cur = ((this.groupCursorMap[g] || 0) % Math.max(1, list.length)) + 1;
      return `${cur}/${list.length}`;
    },

    zoomToBoxObject(box, animate = true) {
      if (!box) return;
      const { w, h } = this.baseDimensions();
      if (!w || !h) return;
      const { vw, vh } = this.viewportDimensions();
      const xmin = Math.max(0, Math.min(1, Number(box.xmin) || 0));
      const ymin = Math.max(0, Math.min(1, Number(box.ymin) || 0));
      const xmax = Math.max(xmin + 0.015, Math.min(1, Number(box.xmax) || 1));
      const ymax = Math.max(ymin + 0.015, Math.min(1, Number(box.ymax) || 1));

      const bw = Math.max(12, (xmax - xmin) * w);
      const bh = Math.max(12, (ymax - ymin) * h);
      const cxNorm = (xmin + xmax) / 2;
      const cyNorm = (ymin + ymax) / 2;

      const padFactor = 1.45;
      const fitScale = Math.min(vw / (bw * padFactor), vh / (bh * padFactor));
      const nextScale = Math.max(1, Math.min(this.maxZoom, Math.max(1.25, fitScale)));
      const clamped = this.clampPan(
        (0.5 - cxNorm) * w * nextScale,
        (0.5 - cyNorm) * h * nextScale,
        nextScale
      );

      if (animate) this.triggerZoomTransition();
      this.zoomScale = nextScale;
      this.panX = clamped.x;
      this.panY = clamped.y;
      this.focusedBoxIdx = typeof box.idx === "number" ? box.idx : 0;
      this.notifyInspectorViewport();
    },

    panToBoxAtCurrentZoom(box, animate = true) {
      if (!box) return;
      const { w, h } = this.baseDimensions();
      if (!w || !h) return;
      const xmin = Math.max(0, Math.min(1, Number(box.xmin) || 0));
      const ymin = Math.max(0, Math.min(1, Number(box.ymin) || 0));
      const xmax = Math.max(xmin + 0.015, Math.min(1, Number(box.xmax) || 1));
      const ymax = Math.max(ymin + 0.015, Math.min(1, Number(box.ymax) || 1));
      const cxNorm = (xmin + xmax) / 2;
      const cyNorm = (ymin + ymax) / 2;
      const s = Math.max(1, Number(this.zoomScale) || 1);
      const clamped = this.clampPan((0.5 - cxNorm) * w * s, (0.5 - cyNorm) * h * s, s);
      if (animate) this.triggerZoomTransition();
      this.panX = clamped.x;
      this.panY = clamped.y;
      this.notifyInspectorViewport();
    },

    toggleZoomBox(boxIdx) {
      const idx = Number(boxIdx) || 0;
      const box = this.boxes[idx];
      if (!box) return;
      if (this.focusedBoxIdx === idx && this.zoomScale > 1.15) {
        this.resetZoom();
      } else {
        this.zoomToBoxObject(box, true);
      }
    },

    zoomToActiveBox(groupNum = 1) {
      const g = Math.max(1, Number(groupNum) || 1);
      const list = this.boxesForGroup(g);
      if (!list.length) return;
      const cur = (this.groupCursorMap[g] || 0) % list.length;
      const target = list[cur];
      if (this.focusedBoxIdx === target.idx && this.zoomScale > 1.15) {
        this.resetZoom();
      } else {
        this.zoomToBoxObject(target, true);
      }
    },

    cycleGroupBoxZoom(groupNum = 1) {
      const g = Math.max(1, Number(groupNum) || 1);
      const list = this.boxesForGroup(g);
      if (list.length <= 1) return;
      const nextCur = ((this.groupCursorMap[g] || 0) + 1) % list.length;
      this.groupCursorMap = { ...this.groupCursorMap, [g]: nextCur };
      this.zoomToBoxObject(list[nextCur], true);
      window.dispatchEvent(
        new CustomEvent("beaker-macro-sync-cursor", {
          detail: { group: g, cursor: nextCur },
        })
      );
    },

    onExternalStepZoom(detail) {
      if (!this.inspectorMode) return;
      const dir = detail && typeof detail.direction === "number" ? detail.direction : 1;
      this.stepZoom(dir);
    },

    onExternalFocusBox(detail) {
      if (!detail || !this.inspectorMode) return;
      if (detail.box) {
        if (detail.toggle && this.focusedBoxIdx === detail.box.idx && this.zoomScale > 1.15) {
          this.resetZoom();
        } else {
          this.zoomToBoxObject(detail.box, true);
        }
      } else if (typeof detail.group === "number") {
        this.zoomToActiveBox(detail.group);
      }
    },

    onExternalGroupSelect(detail) {
      if (!detail || !this.inspectorMode) return;
      let targetBox = detail.box || null;
      if (!targetBox && typeof detail.group === "number") {
        const g = Math.max(1, Number(detail.group) || 1);
        const list = this.boxesForGroup(g);
        const cur = (this.groupCursorMap[g] || 0) % Math.max(1, list.length);
        targetBox = list[cur] || null;
      }
      if (!targetBox) return;
      if (this.focusedBoxIdx !== null && this.zoomScale > 1.05) {
        this.zoomToBoxObject(targetBox, true);
      } else if (this.zoomScale > 1.01) {
        this.panToBoxAtCurrentZoom(targetBox, true);
      }
    },

    onWheelZoom(event) {
      const vp = this.$refs.viewportEl;
      if (!vp) return;
      const rect = vp.getBoundingClientRect();
      const px = event.clientX - rect.left;
      const py = event.clientY - rect.top;
      const delta = -event.deltaY;
      const factor = delta > 0 ? 1.18 : 1 / 1.18;
      this.isAnimatingZoom = false;
      this.focusedBoxIdx = null;
      this.zoomAboutPoint(this.zoomScale * factor, px, py, false);
    },

    onPointerDown(event) {
      const isMiddleMouse = event.pointerType === "mouse" && event.button === 1;
      const forcePan = Boolean(this.spacePressed || isMiddleMouse);
      if (!forcePan && (this.drawBoxMode || this.boxTransform)) return;
      if (event.pointerType === "mouse" && event.button !== 0 && event.button !== 1) return;
      if (isMiddleMouse) {
        event.preventDefault();
      }
      if (!this.activePointers) this.activePointers = new Map();
      this.activePointers.set(event.pointerId, {
        x: event.clientX,
        y: event.clientY,
      });

      if (this.activePointers.size === 2) {
        const pts = Array.from(this.activePointers.values());
        const vpRect = this.$refs.viewportEl
          ? this.$refs.viewportEl.getBoundingClientRect()
          : { left: 0, top: 0 };
        this.pinchStart = {
          dist: Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y)),
          scale: this.zoomScale,
          midX: (pts[0].x + pts[1].x) / 2 - vpRect.left,
          midY: (pts[0].y + pts[1].y) / 2 - vpRect.top,
        };
        this.dragStart = null;
        this.isAnimatingZoom = false;
      } else if (this.activePointers.size === 1) {
        this.dragStart = {
          pointerId: event.pointerId,
          startX: event.clientX,
          startY: event.clientY,
          originPanX: this.panX,
          originPanY: this.panY,
          forcePan,
          captured: false,
        };
        this.isAnimatingZoom = false;
      }
    },

    onPointerMove(event) {
      if (this.boxTransform && this.boxTransform.pointerId === event.pointerId) {
        this.onBoxTransformPointerMove(event);
        return;
      }
      if (!this.activePointers || !this.activePointers.has(event.pointerId)) return;
      this.activePointers.set(event.pointerId, {
        x: event.clientX,
        y: event.clientY,
      });

      if (this.activePointers.size === 2 && this.pinchStart) {
        event.preventDefault();
        const pts = Array.from(this.activePointers.values());
        const dist = Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
        const nextScale = this.pinchStart.scale * (dist / this.pinchStart.dist);
        this.focusedBoxIdx = null;
        this.zoomAboutPoint(nextScale, this.pinchStart.midX, this.pinchStart.midY, false);
        this.suppressNextClick = true;
        return;
      }

      if (
        this.dragStart &&
        this.dragStart.pointerId === event.pointerId &&
        (this.zoomScale > 1.005 ||
          this.dragStart.forcePan ||
          Math.abs(this.panX) > 0.5 ||
          Math.abs(this.panY) > 0.5)
      ) {
        const dx = event.clientX - this.dragStart.startX;
        const dy = event.clientY - this.dragStart.startY;
        const threshold = this.dragStart.forcePan ? 2 : 5;
        if (!this.dragStart.captured && Math.hypot(dx, dy) > threshold) {
          this.dragStart.captured = true;
          this.isPanning = true;
          this.suppressNextClick = true;
          if (this.$refs.viewportEl && this.$refs.viewportEl.setPointerCapture) {
            try {
              this.$refs.viewportEl.setPointerCapture(event.pointerId);
            } catch (_err) {}
          }
        }
        if (this.dragStart.captured) {
          event.preventDefault();
          const clamped = this.clampPan(
            this.dragStart.originPanX + dx,
            this.dragStart.originPanY + dy,
            this.zoomScale
          );
          this.panX = clamped.x;
          this.panY = clamped.y;
          this.notifyInspectorViewport();
        }
      }
    },

    onPointerUp(event) {
      if (this.boxTransform && this.boxTransform.pointerId === event.pointerId) {
        this.onBoxTransformPointerUp(event);
      }
      if (this.activePointers) {
        this.activePointers.delete(event.pointerId);
      }
      if (this.dragStart && this.dragStart.pointerId === event.pointerId) {
        if (this.dragStart.captured && this.$refs.viewportEl && this.$refs.viewportEl.releasePointerCapture) {
          try {
            this.$refs.viewportEl.releasePointerCapture(event.pointerId);
          } catch (_err) {}
        }
        this.dragStart = null;
      }
      if (!this.activePointers || this.activePointers.size < 2) {
        this.pinchStart = null;
      }
      if (!this.activePointers || this.activePointers.size === 0) {
        this.isPanning = false;
        setTimeout(() => {
          this.suppressNextClick = false;
        }, 60);
      }
    },

    onViewportClickCapture(event) {
      if (this.suppressNextClick) {
        event.stopPropagation();
        event.preventDefault();
        this.suppressNextClick = false;
      }
    },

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
      if (
        this.stageMode === "pcb_inspector" &&
        window.BeakerStudioCanvas &&
        typeof window.BeakerStudioCanvas.clientPointToStageNormalized === "function"
      ) {
        const pt = window.BeakerStudioCanvas.clientPointToStageNormalized(
          event.clientX,
          event.clientY,
          rect,
          this.rotationDeg
        );
        if (pt) {
          this.crosshairX = Math.max(0, Math.min(1000, Math.round(pt.x * 10000) / 10));
          this.crosshairY = Math.max(0, Math.min(1000, Math.round(pt.y * 10000) / 10));
          this.crosshairVisible = true;
          return;
        }
      }
      const nx = ((event.clientX - rect.left) / rect.width) * 1000;
      const ny = ((event.clientY - rect.top) / rect.height) * 1000;
      this.crosshairX = Math.max(0, Math.min(1000, Math.round(nx * 10) / 10));
      this.crosshairY = Math.max(0, Math.min(1000, Math.round(ny * 10) / 10));
      this.crosshairVisible = true;
    },

    zoomToActiveInspectorBox(toggle = true) {
      if (typeof this.currentMacroBox !== "function") return;
      const box = this.currentMacroBox();
      if (!box) return;
      if (toggle && this.focusedBoxIdx === box.idx && this.zoomScale > 1.15) {
        this.resetZoom();
      } else {
        this.zoomToBoxObject(box, true);
      }
    },

    stageNormalizedPoint(clientX, clientY) {
      const el = this.$refs.stageEl;
      if (!el) return null;
      const rect = el.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      if (
        this.stageMode === "pcb_inspector" &&
        window.BeakerStudioCanvas &&
        typeof window.BeakerStudioCanvas.clientPointToStageNormalized === "function"
      ) {
        return window.BeakerStudioCanvas.clientPointToStageNormalized(
          clientX,
          clientY,
          rect,
          this.rotationDeg
        );
      }
      return {
        x: Math.max(0, Math.min(1, (clientX - rect.left) / rect.width)),
        y: Math.max(0, Math.min(1, (clientY - rect.top) / rect.height)),
      };
    },

    onDrawMouseDown(event) {
      if (event.button !== 0) return;
      const pt = this.stageNormalizedPoint(event.clientX, event.clientY);
      if (!pt) return;
      this.drawDraft = { startX: pt.x, startY: pt.y, curX: pt.x, curY: pt.y };
    },

    onDrawMouseMove(event) {
      if (!this.drawDraft) return;
      const pt = this.stageNormalizedPoint(event.clientX, event.clientY);
      if (!pt) return;
      this.drawDraft = { ...this.drawDraft, curX: pt.x, curY: pt.y };
    },

    onDrawMouseUp(event) {
      if (!this.drawDraft) return;
      if (event && typeof event.clientX === "number") {
        const pt = this.stageNormalizedPoint(event.clientX, event.clientY);
        if (pt) {
          this.drawDraft = { ...this.drawDraft, curX: pt.x, curY: pt.y };
        }
      }
      this.finalizeDrawBoxDraft();
    },

    onDrawTouchStart(event) {
      const touch = event.touches && event.touches[0];
      if (!touch) return;
      const pt = this.stageNormalizedPoint(touch.clientX, touch.clientY);
      if (!pt) return;
      this.drawDraft = { startX: pt.x, startY: pt.y, curX: pt.x, curY: pt.y };
    },

    onDrawTouchMove(event) {
      if (!this.drawDraft) return;
      const touch = event.touches && event.touches[0];
      if (!touch) return;
      const pt = this.stageNormalizedPoint(touch.clientX, touch.clientY);
      if (!pt) return;
      this.drawDraft = { ...this.drawDraft, curX: pt.x, curY: pt.y };
    },

    onDrawTouchEnd(event) {
      if (!this.drawDraft) return;
      const touch = event.changedTouches && event.changedTouches[0];
      if (touch) {
        const pt = this.stageNormalizedPoint(touch.clientX, touch.clientY);
        if (pt) {
          this.drawDraft = { ...this.drawDraft, curX: pt.x, curY: pt.y };
        }
      }
      this.finalizeDrawBoxDraft();
    },

    cancelDrawBoxGesture() {
      this.drawDraft = null;
    },

    drawDraftStyle() {
      if (!this.drawDraft) return "display: none;";
      const x = Math.min(this.drawDraft.startX, this.drawDraft.curX) * 100;
      const y = Math.min(this.drawDraft.startY, this.drawDraft.curY) * 100;
      const w = Math.abs(this.drawDraft.curX - this.drawDraft.startX) * 100;
      const h = Math.abs(this.drawDraft.curY - this.drawDraft.startY) * 100;
      return `left: ${x.toFixed(2)}%; top: ${y.toFixed(2)}%; width: ${w.toFixed(2)}%; height: ${h.toFixed(2)}%;`;
    },

    finalizeDrawBoxDraft() {
      const draft = this.drawDraft;
      this.drawDraft = null;
      if (!draft) return;
      const x = Math.min(draft.startX, draft.curX);
      const y = Math.min(draft.startY, draft.curY);
      const w = Math.abs(draft.curX - draft.startX);
      const h = Math.abs(draft.curY - draft.startY);
      if (w < 0.015 || h < 0.015) {
        return;
      }
      if (typeof this.commitDrawnBox === "function") {
        this.commitDrawnBox({ x, y, w, h });
      }
    },

    isTransformableBox(rb) {
      if (!this.inspectorMode || !rb || this.drawBoxMode) return false;
      if (this.stageMode === "pcb_inspector" && (this.canEdit === false || this.fullImageSelected === true)) {
        return false;
      }
      const inc = typeof this.isIncluded === "function" ? this.isIncluded(rb.itemIdx) : true;
      if (!inc) return false;
      const activeLocal =
        typeof this.activeBoxIndexFor === "function" ? this.activeBoxIndexFor(rb.itemIdx) : 0;
      return this.currentIndex === rb.itemIdx && activeLocal === rb.localIdx;
    },

    isTransformingBox(rb) {
      return Boolean(
        this.boxTransform &&
          rb &&
          this.boxTransform.itemIdx === rb.itemIdx &&
          this.boxTransform.localIdx === rb.localIdx &&
          this.boxTransform.moved
      );
    },

    onBoxHandlePointerDown(event, rb, dir) {
      if (this.spacePressed || (event.pointerType === "mouse" && event.button === 1)) {
        return;
      }
      if (!this.isTransformableBox(rb)) return;
      if (event.pointerType === "mouse" && event.button !== 0) return;
      const stage = this.$refs.stageEl;
      if (!stage) return;
      const rect = stage.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      event.stopPropagation();
      event.preventDefault();
      const captureEl = event.currentTarget;
      let captured = false;
      if (captureEl && typeof captureEl.setPointerCapture === "function") {
        try {
          captureEl.setPointerCapture(event.pointerId);
          captured = true;
        } catch (_err) {}
      }
      this.boxTransform = {
        pointerId: event.pointerId,
        captureEl,
        captured,
        mode: String(dir || "se"),
        itemIdx: rb.itemIdx,
        localIdx: rb.localIdx,
        flatIdx: rb.flatIdx,
        startClientX: event.clientX,
        startClientY: event.clientY,
        startRect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
        startBox: { x: rb.x, y: rb.y, w: rb.w, h: rb.h },
        moved: false,
      };
      this.isAnimatingZoom = false;
    },

    onBoxBodyPointerDown(event, rb) {
      if (this.spacePressed || (event.pointerType === "mouse" && event.button === 1)) {
        return;
      }
      if (event.pointerType === "touch" && this.zoomScale > 1.01) {
        return;
      }
      if (!this.isTransformableBox(rb)) return;
      if (event.pointerType === "mouse" && event.button !== 0) return;
      if (
        event.target &&
        typeof event.target.closest === "function" &&
        event.target.closest(".bbox-transform-handle")
      ) {
        return;
      }
      const stage = this.$refs.stageEl;
      if (!stage) return;
      const rect = stage.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      event.stopPropagation();
      const captureEl = event.currentTarget;
      let captured = false;
      if (captureEl && typeof captureEl.setPointerCapture === "function") {
        try {
          captureEl.setPointerCapture(event.pointerId);
          captured = true;
        } catch (_err) {}
      }
      this.boxTransform = {
        pointerId: event.pointerId,
        captureEl,
        captured,
        mode: "move",
        itemIdx: rb.itemIdx,
        localIdx: rb.localIdx,
        flatIdx: rb.flatIdx,
        startClientX: event.clientX,
        startClientY: event.clientY,
        startRect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
        startBox: { x: rb.x, y: rb.y, w: rb.w, h: rb.h },
        moved: false,
      };
      this.isAnimatingZoom = false;
    },

    onBoxTransformPointerMove(event) {
      const bt = this.boxTransform;
      if (!bt || bt.pointerId !== event.pointerId) return;
      const dxPx = event.clientX - bt.startClientX;
      const dyPx = event.clientY - bt.startClientY;
      if (!bt.moved && bt.mode === "move" && Math.hypot(dxPx, dyPx) < 2) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      const stage = this.$refs.stageEl;
      const curRect = stage ? stage.getBoundingClientRect() : bt.startRect;
      const { dx, dy } =
        this.stageMode === "pcb_inspector" &&
        window.BeakerStudioCanvas &&
        typeof window.BeakerStudioCanvas.pointerDeltaToNormalized === "function"
          ? window.BeakerStudioCanvas.pointerDeltaToNormalized(
              bt.startClientX,
              bt.startClientY,
              event.clientX,
              event.clientY,
              bt.startRect,
              curRect,
              this.rotationDeg
            )
          : window.beakerPointerDeltaToNormalized(
              bt.startClientX,
              bt.startClientY,
              event.clientX,
              event.clientY,
              bt.startRect,
              curRect
            );
      const nextRect = window.beakerComputeBoxTransform(
        bt.startBox,
        bt.mode,
        dx,
        dy,
        window.BEAKER_BBOX_MIN_SIZE
      );
      if (!bt.moved && typeof this.beginInspectorBoxTransform === "function") {
        this.beginInspectorBoxTransform(bt.itemIdx);
      }
      bt.moved = true;
      this.suppressNextClick = true;
      if (typeof this.updateInspectorBoxRect === "function") {
        this.updateInspectorBoxRect(bt.itemIdx, bt.localIdx, nextRect, false);
      }
      if (this.hoveredBox !== null) {
        this.setHoveredBox(
          Math.round(nextRect.x * 10000) / 10,
          Math.round(nextRect.y * 10000) / 10,
          Math.round(nextRect.w * 10000) / 10,
          Math.round(nextRect.h * 10000) / 10,
          bt.flatIdx
        );
      }
    },

    onBoxTransformPointerUp(event) {
      const bt = this.boxTransform;
      if (!bt || bt.pointerId !== event.pointerId) return;
      if (bt.captured && bt.captureEl && typeof bt.captureEl.releasePointerCapture === "function") {
        try {
          bt.captureEl.releasePointerCapture(event.pointerId);
        } catch (_err) {}
      }
      const didMove = bt.moved;
      const { itemIdx, localIdx } = bt;
      this.boxTransform = null;
      if (didMove) {
        event.stopPropagation();
        if (typeof this.commitInspectorBoxTransform === "function") {
          this.commitInspectorBoxTransform(itemIdx, localIdx);
        }
        setTimeout(() => {
          this.suppressNextClick = false;
        }, 60);
      } else if (typeof this.endInspectorBoxTransform === "function") {
        this.endInspectorBoxTransform();
      }
    },

    onStageMouseLeave() {
      this.crosshairVisible = false;
      if (!this.boxTransform || !this.boxTransform.moved) {
        this.hoveredBox = null;
      }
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
    initialServerCount: Math.max(1, Number(initialBatchCount) || 1),
    batchTotal: Math.max(1, Number(initialBatchCount) || 1),
    items: [],
    itemFootprints: {},
    excludedMap: {},
    query: "",
    group: "all",
    results: [],
    loading: false,
    stagedImageUrl: "",
    preselectedLocationId: "",
    aiPromptHint: "",
    aiNoteOpen: false,
    detections: [],
    itemMetaMap: {},
    macroSourceImg: null,
    macroImageLoaded: false,
    imageNaturalWidth: 0,
    imageNaturalHeight: 0,
    defaultConfidence: 0.85,
    fullImageSelected: false,
    macroCursorMap: {},
    boxCursorByUid: {},
    mobileInspectorTab: "details",
    mobileTelemetryOpen: false,
    mobileFootprintExpanded: false,
    stageViewMode: "overview",
    drawBoxMode: false,
    clearedBoxesUndoSnapshot: null,
    _boxUndoSnapshot: null,
    boxTransformInFlight: false,
    boxModifiedBeforeDrag: false,
    macroRotation: 0,
    macroHighContrast: false,
    ocrApplyTarget: "both",
    ocrExpandedMap: {},
    ocrPillsExpandedMap: {},
    ocrMaxVisiblePills: 6,
    uidSeq: 0,
    jobId: "",
    userId: "1",
    contributeToPartlens: true,
    errorBannerDismissed: false,
    inspectorScrollTop: 0,
    stageViewport: {
      zoomScale: 1,
      panRatioX: 0,
      panRatioY: 0,
      focusedBoxIdx: null,
      groupCursorMap: {},
    },
    loupeBaseFitScale: 1,
    loupeCropFitScale: 1,
    loupeZoomFactor: 1,
    loupeBaseCssW: 0,
    loupeBaseCssH: 0,
    loupePanX: 0,
    loupePanY: 0,
    loupeIsPanning: false,
    loupeAnimating: false,
    loupeAnimTimer: null,
    loupePointers: null,
    loupeDragStart: null,
    loupePinchStart: null,
    spacePressed: false,
    inspectorHydrated: false,
    isDismissing: false,
    isSubmitting: false,
    saveTimer: null,
    _onPageHideBound: null,
    _onVisChangeBound: null,
    _onMacroSyncBound: null,
    _onApplyValBound: null,
    resistorScanPreviewVisible: false,
    resistorBatchFeedback: "",
    reanalyzeProvider: "openai_compatible",
    reanalyzeModel: "",
    reanalyzeModels: [],
    reanalyzeModelsLoading: false,
    _resistorFeedbackTimer: null,
    existingCategories: [],
    domainCategories: {},
    categoryDropdownIdx: null,
    categoryFilterActive: false,
    categoryActiveOptionIdx: -1,
    activeDomain: "electronics",
    saveAsCollection: false,
    collectionName: "",
    collectionParentLocationId: "",
    fastenersQtyOpenMap: {},

    inferPluginTypeFromCategory(catPath, catSlug) {
      const slug = String(catSlug || "").trim().toLowerCase();
      if (slug.startsWith("fasteners")) return "fasteners";
      if (slug.startsWith("electronics")) return "electronics";
      if (slug.startsWith("filament")) return "filament";
      if (slug.startsWith("literature")) return "literature";
      const rawPath = String(catPath || "").trim();
      if (!rawPath) return "";
      const root = rawPath.replace(/›/g, ">").split(">")[0].trim().toLowerCase();
      if (
        root.includes("fastener") ||
        root.includes("eisenwaren") ||
        root.includes("schraub") ||
        root.includes("verbindungselement") ||
        root.includes("normteil")
      ) {
        return "fasteners";
      }
      if (root.includes("electronic") || root.includes("elektronik")) return "electronics";
      if (root.includes("filament")) return "filament";
      if (root.includes("literatur") || root.includes("book")) return "literature";
      return "";
    },

    effectivePluginType(idx = this.currentIndex) {
      const it = this.items[idx];
      if (!it) return this.activeDomain || "electronics";
      const fromCat = this.inferPluginTypeFromCategory(it.categoryPath, it.categorySlug);
      if (fromCat === "fasteners") return "fasteners";
      const explicit = String(it.pluginType || "").trim().toLowerCase();
      if (explicit) {
        return explicit;
      }
      if (fromCat) return fromCat;
      return this.activeDomain || "electronics";
    },

    isFastenersItem(idx = this.currentIndex) {
      return this.effectivePluginType(idx) === "fasteners";
    },

    hasAnyFastenersItem() {
      if (this.activeDomain === "fasteners") return true;
      return this.items.some((_, i) => this.isIncluded(i) && this.isFastenersItem(i));
    },

    canOfferCollectionSave() {
      return this.hasAnyFastenersItem() && (this.totalItems > 1 || Boolean(this.stagedImageUrl) || this.saveAsCollection);
    },

    suggestCollectionName() {
      const threads = [];
      this.items.forEach((it, idx) => {
        if (!this.isIncluded(idx) || !this.isFastenersItem(idx)) return;
        const t = String(it.thread || "").trim().toUpperCase();
        if (t && !threads.includes(t)) threads.push(t);
      });
      const baseLabel = window.beakerT("capture.collection_default_name") || "Sortimentskasten";
      if (threads.length === 1) {
        return `${threads[0]} ${baseLabel}`;
      }
      return "";
    },

    onToggleSaveAsCollection() {
      if (this.saveAsCollection) {
        if (!String(this.collectionName || "").trim()) {
          const sugg = this.suggestCollectionName();
          if (sugg) this.collectionName = sugg;
        }
        if (!String(this.collectionParentLocationId || "").trim() && this.preselectedLocationId) {
          this.collectionParentLocationId = String(this.preselectedLocationId);
        }
      }
      this.scheduleSaveState(true);
    },

    defaultCategoryRootForDomain(dom) {
      if (dom === "fasteners") {
        const match = (this.existingCategories || []).find((c) => this.inferPluginTypeFromCategory(c, "") === "fasteners");
        if (match) return match.split(">")[0].trim();
        const tr = window.beakerT("plugins.fasteners.display_name");
        return tr && tr !== "plugins.fasteners.display_name" ? tr : "Fasteners & Hardware";
      }
      if (dom === "filament") return "Filaments";
      if (dom === "literature") return "Literature";
      if (dom && dom !== "electronics") {
        const tr = window.beakerT(`plugins.${dom}.display_name`);
        if (tr && tr !== `plugins.${dom}.display_name`) return tr;
        return dom.charAt(0).toUpperCase() + dom.slice(1);
      }
      const matchEl = (this.existingCategories || []).find((c) => this.inferPluginTypeFromCategory(c, "") === "electronics");
      return matchEl ? matchEl.split(">")[0].trim() : "Electronics";
    },

    setInspectorDomain(dom) {
      const nextDom = String(dom || "").trim().toLowerCase() || "electronics";
      const prevDom = this.activeDomain || "electronics";
      this.activeDomain = nextDom;
      this.items.forEach((it, idx) => {
        const curType = this.effectivePluginType(idx);
        if (idx === this.currentIndex || curType === prevDom) {
          it.pluginType = nextDom;
          const catDom = this.inferPluginTypeFromCategory(it.categoryPath, it.categorySlug);
          if (!catDom || catDom !== nextDom) {
            it.categoryPath = this.defaultCategoryRootForDomain(nextDom);
            it.categorySlug = nextDom === "fasteners" ? "fasteners.screws_bolts" : "";
            it.isNewCategory = false;
          }
          if (nextDom === "fasteners") {
            if (!it.fillLevel) it.fillLevel = "FULL";
            if (it.minQuantity === 2) it.minQuantity = 0;
          }
        }
      });
      if (nextDom !== "fasteners") {
        this.saveAsCollection = false;
      }
      this.scheduleSaveState(true);
    },

    itemFillLevel(idx) {
      const it = this.items[idx];
      const raw = String((it && it.fillLevel) || "").trim().toUpperCase();
      return ["FULL", "MEDIUM", "LOW", "EMPTY"].includes(raw) ? raw : "FULL";
    },

    setItemFillLevel(idx, level) {
      const it = this.items[idx];
      if (!it) return;
      const clean = String(level || "FULL").trim().toUpperCase();
      if (!["FULL", "MEDIUM", "LOW", "EMPTY"].includes(clean)) return;
      it.fillLevel = clean;
      this.scheduleSaveState(false);
    },

    isFastenersQtyOpen(idx) {
      return Boolean(this.fastenersQtyOpenMap && this.fastenersQtyOpenMap[idx]);
    },

    toggleFastenersQtyOpen(idx) {
      this.fastenersQtyOpenMap = {
        ...(this.fastenersQtyOpenMap || {}),
        [idx]: !this.isFastenersQtyOpen(idx),
      };
    },

    buildInitialResistorAnalyzer(it) {
      const S = window.BeakerResistorScanner;
      const initLocked = Boolean(
        (it && it.color_bands_locked) ||
          (it && it.resistorAnalyzer && it.resistorAnalyzer.color_bands_locked)
      );
      if (it && it.resistorAnalyzer && typeof it.resistorAnalyzer === "object") {
        const ra = it.resistorAnalyzer;
        const mode = ra.bandMode === 5 ? 5 : 4;
        const body = ra.bodyType === "metal" || ra.bodyType === "carbon"
          ? ra.bodyType
          : (mode === 5 ? "metal" : "carbon");
        const bands = S
          ? S.sanitizeBands(ra.bands, mode, body)
          : ["yellow", "violet", "red", "gold", "brown"];
        return {
          bandMode: mode,
          bodyType: body,
          bands,
          activeSlot: Math.max(0, Math.min(mode - 1, Number(ra.activeSlot) || 0)),
          scannedOnce: Boolean(ra.scannedOnce),
          scanStatus: String(ra.scanStatus || ""),
          scanDetected: Boolean(ra.scanDetected),
          color_bands_locked: initLocked,
        };
      }
      if (it && Array.isArray(it.resistorBands) && it.resistorBands.length >= 3 && S) {
        const mode = it.resistorBandMode === 5 ? 5 : 4;
        const body = it.resistorBodyType === "metal" || it.resistorBodyType === "carbon"
          ? it.resistorBodyType
          : (mode === 5 ? "metal" : "carbon");
        return {
          bandMode: mode,
          bodyType: body,
          bands: S.sanitizeBands(it.resistorBands, mode, body),
          activeSlot: 0,
          scannedOnce: true,
          scanStatus: "",
          scanDetected: true,
          color_bands_locked: initLocked,
        };
      }
      if (it && it.value && S) {
        const parsedOhms = S.parseResistanceString(it.value);
        const isPrecision = /±\s*(?:1|0[.,]\d+)\s*%/.test(String(it.value));
        const mode = isPrecision ? 5 : 4;
        const body = mode === 5 ? "metal" : "carbon";
        const bands = parsedOhms && parsedOhms > 0
          ? S.encodeOhmsToBands(parsedOhms, mode)
          : S.sanitizeBands(null, mode, body);
        return {
          bandMode: mode,
          bodyType: body,
          bands,
          activeSlot: 0,
          scannedOnce: false,
          scanStatus: "",
          scanDetected: false,
          color_bands_locked: initLocked,
        };
      }
      return {
        bandMode: 4,
        bodyType: "carbon",
        bands: ["yellow", "violet", "red", "gold", "brown"],
        activeSlot: 0,
        scannedOnce: false,
        scanStatus: "",
        scanDetected: false,
        color_bands_locked: initLocked,
      };
    },

    isColorBandsLocked(idx = this.currentIndex, localBoxIdx = null) {
      const it = this.items[idx];
      if (!it) return false;
      if (it.color_bands_locked || (it.resistorAnalyzer && it.resistorAnalyzer.color_bands_locked)) {
        return true;
      }
      if (Array.isArray(it.boxes) && it.boxes.length > 0) {
        const bIdx = typeof localBoxIdx === "number" ? localBoxIdx : this.activeBoxIndexFor(idx);
        const b = it.boxes[bIdx];
        if (b && b.color_bands_locked) return true;
      }
      return false;
    },

    setColorBandsLocked(idx, locked = true) {
      const it = this.items[idx];
      if (!it) return;
      const flag = Boolean(locked);
      it.color_bands_locked = flag;
      const ra = this.ensureResistorAnalyzer(idx);
      if (ra) {
        ra.color_bands_locked = flag;
      }
      if (Array.isArray(it.boxes)) {
        it.boxes.forEach((b) => {
          if (b) b.color_bands_locked = flag;
        });
      }
    },

    ensureResistorAnalyzer(idx) {
      const it = this.items[idx];
      if (!it) return null;
      if (!it.resistorAnalyzer || typeof it.resistorAnalyzer !== "object") {
        it.resistorAnalyzer = this.createInitialResistorFallback(it);
      }
      return it.resistorAnalyzer;
    },

    createInitialResistorFallback(it) {
      return this.buildInitialResistorAnalyzer(it);
    },

    isResistorItem(idx = this.currentIndex) {
      if (this.effectivePluginType(idx) !== "electronics") return false;
      const it = this.items[idx];
      if (!it || it.mergedIntoUid) return false;
      const cat = String(it.categoryPath || "").trim();
      if (/\b(?:resistors?|widerst(?:and|ände|aende))\b/i.test(cat)) {
        return true;
      }
      if (
        /\b(?:capacitors?|kondensator|inductors?|induktiv|spule|transistors?|integrated circuits?|microcontrollers?|diodes?|leds?|connectors?|boards?|relays?|switches|displays?|potentiometers?)\b/i.test(
          cat
        )
      ) {
        return false;
      }
      return String(it.componentClass || "").trim().toLowerCase() === "resistor";
    },

    normalizeCategoryPathString(val) {
      return String(val || "")
        .split(">")
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean)
        .join(" > ");
    },

    categoriesForDomain(dom) {
      const key = String(dom || this.activeDomain || "electronics").trim().toLowerCase();
      if (this.domainCategories && Array.isArray(this.domainCategories[key])) {
        return this.domainCategories[key];
      }
      if (this.domainCategories && Object.keys(this.domainCategories).length > 0) {
        return [];
      }
      return Array.isArray(this.existingCategories) ? this.existingCategories : [];
    },

    isExistingCategoryPath(val, idx = this.currentIndex) {
      const norm = this.normalizeCategoryPathString(val);
      if (!norm) return false;
      return this.categoriesForDomain(this.effectivePluginType(idx)).some(
        (cat) => this.normalizeCategoryPathString(cat) === norm
      );
    },

    isCategoryDropdownOpen(idx) {
      return this.categoryDropdownIdx === idx;
    },

    isCategoryCurrentValue(idx, opt) {
      const it = this.items[idx];
      if (!it) return false;
      const cur = this.normalizeCategoryPathString(it.categoryPath);
      return Boolean(cur) && cur === this.normalizeCategoryPathString(opt);
    },

    categoryOptionsFor(idx) {
      const all = this.categoriesForDomain(this.effectivePluginType(idx));
      if (!all.length) return [];
      if (!this.categoryFilterActive || this.categoryDropdownIdx !== idx) {
        return all;
      }
      const it = this.items[idx];
      const q = String((it && it.categoryPath) || "").trim().toLowerCase();
      if (!q) return all;
      return all.filter((opt) => String(opt || "").toLowerCase().includes(q));
    },

    scrollActiveCategoryOptionIntoView(idx) {
      if (!this.$el || typeof this.$el.querySelector !== "function") return;
      const listEl = this.$el.querySelector(`[data-cat-dropdown="${idx}"]`);
      if (!listEl) return;
      const activeEl = listEl.querySelector(".cat-combobox-option.is-active");
      if (!activeEl) return;
      const top = activeEl.offsetTop;
      const bottom = top + activeEl.offsetHeight;
      if (top < listEl.scrollTop) {
        listEl.scrollTop = Math.max(0, top - 4);
      } else if (bottom > listEl.scrollTop + listEl.clientHeight) {
        listEl.scrollTop = bottom - listEl.clientHeight + 4;
      }
    },

    openCategoryDropdown(idx, filterByInput = false) {
      this.categoryDropdownIdx = idx;
      this.categoryFilterActive = Boolean(filterByInput);
      const opts = this.categoryOptionsFor(idx);
      const matchIdx = opts.findIndex((opt) => this.isCategoryCurrentValue(idx, opt));
      this.categoryActiveOptionIdx = matchIdx >= 0 ? matchIdx : -1;
      if (this.$nextTick) {
        this.$nextTick(() => this.scrollActiveCategoryOptionIntoView(idx));
      }
    },

    onCategoryInputClick(idx) {
      if (!this.isCategoryDropdownOpen(idx)) {
        this.openCategoryDropdown(idx, false);
      }
    },

    closeCategoryDropdown() {
      this.categoryDropdownIdx = null;
      this.categoryFilterActive = false;
      this.categoryActiveOptionIdx = -1;
    },

    toggleCategoryDropdown(idx) {
      if (this.isCategoryDropdownOpen(idx)) {
        if (this.categoryFilterActive) {
          this.openCategoryDropdown(idx, false);
          return;
        }
        this.closeCategoryDropdown();
        return;
      }
      this.openCategoryDropdown(idx, false);
      if (this.$el && typeof this.$el.querySelector === "function") {
        const inputEl = this.$el.querySelector(`#inspector-cat-${idx}`);
        if (inputEl && typeof inputEl.focus === "function") {
          inputEl.focus();
        }
      }
    },

    onCategoryInput(idx) {
      this.categoryDropdownIdx = idx;
      this.categoryFilterActive = true;
      this.categoryActiveOptionIdx = -1;
      this.onCategoryPathEdited(idx);
    },

    selectCategoryOption(idx, opt) {
      const it = this.items[idx];
      if (!it) return;
      it.categoryPath = String(opt || "");
      this.closeCategoryDropdown();
      this.onCategoryPathEdited(idx);
    },

    onCategoryKeydown(event, idx) {
      if (!event) return;
      if (event.key === "Tab") {
        this.closeCategoryDropdown();
        return;
      }
      if (event.key === "Escape") {
        if (this.isCategoryDropdownOpen(idx)) {
          event.preventDefault();
          event.stopPropagation();
          this.closeCategoryDropdown();
        }
        return;
      }
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        if (!this.isCategoryDropdownOpen(idx)) {
          const all = this.categoriesForDomain(this.effectivePluginType(idx));
          if (!all.length) return;
          event.preventDefault();
          this.openCategoryDropdown(idx, false);
          if (this.categoryActiveOptionIdx < 0) {
            this.categoryActiveOptionIdx = event.key === "ArrowDown" ? 0 : all.length - 1;
          }
          if (this.$nextTick) {
            this.$nextTick(() => this.scrollActiveCategoryOptionIntoView(idx));
          }
          return;
        }
        const opts = this.categoryOptionsFor(idx);
        if (!opts.length) return;
        event.preventDefault();
        if (event.key === "ArrowDown") {
          this.categoryActiveOptionIdx =
            this.categoryActiveOptionIdx < 0
              ? 0
              : (this.categoryActiveOptionIdx + 1) % opts.length;
        } else {
          this.categoryActiveOptionIdx =
            this.categoryActiveOptionIdx <= 0
              ? opts.length - 1
              : this.categoryActiveOptionIdx - 1;
        }
        if (this.$nextTick) {
          this.$nextTick(() => this.scrollActiveCategoryOptionIntoView(idx));
        }
        return;
      }
      if (event.key === "Enter" && this.isCategoryDropdownOpen(idx)) {
        const opts = this.categoryOptionsFor(idx);
        if (this.categoryActiveOptionIdx >= 0 && this.categoryActiveOptionIdx < opts.length) {
          event.preventDefault();
          this.selectCategoryOption(idx, opts[this.categoryActiveOptionIdx]);
        }
      }
    },

    onCategoryPathEdited(idx) {
      const it = this.items[idx];
      if (!it) return;
      const inferredDomain = this.inferPluginTypeFromCategory(it.categoryPath, it.categorySlug);
      if (inferredDomain) {
        it.pluginType = inferredDomain;
        if (inferredDomain === "fasteners") {
          if (!it.fillLevel) it.fillLevel = "FULL";
          if (it.minQuantity === 2) it.minQuantity = 0;
        }
        if (idx === this.currentIndex) {
          this.activeDomain = inferredDomain;
        }
      }
      if (this.categoriesForDomain(this.effectivePluginType(idx)).length > 0) {
        const trimmed = String(it.categoryPath || "").trim();
        it.isNewCategory = Boolean(trimmed) && !this.isExistingCategoryPath(trimmed, idx);
      }
      if (this.isResistorItem(idx)) {
        this.ensureResistorAnalyzer(idx);
        if (this.macroImageLoaded && !it.resistorAnalyzer.scannedOnce) {
          this.$nextTick(() =>
            this.scanResistorItemCrop(idx, { applyToFields: true, renderPreview: idx === this.currentIndex })
          );
        }
      }
      this.scheduleSaveState(false);
    },

    resistorPaletteColors() {
      const S = window.BeakerResistorScanner;
      return S ? S.IEC_COLORS : [];
    },

    resistorBandModeFor(idx) {
      const ra = this.ensureResistorAnalyzer(idx);
      return ra && ra.bandMode === 5 ? 5 : 4;
    },

    resistorBodyTypeFor(idx) {
      const ra = this.ensureResistorAnalyzer(idx);
      return ra && ra.bodyType === "metal" ? "metal" : "carbon";
    },

    resistorActiveSlotFor(idx) {
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra) return 0;
      const mode = ra.bandMode === 5 ? 5 : 4;
      return Math.max(0, Math.min(mode - 1, Number(ra.activeSlot) || 0));
    },

    resistorSlotIndicesFor(idx) {
      return this.resistorBandModeFor(idx) === 5 ? [0, 1, 2, 3, 4] : [0, 1, 2, 3];
    },

    resistorBandKey(idx, slotIdx) {
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra || !Array.isArray(ra.bands)) return "brown";
      return ra.bands[slotIdx] || "brown";
    },

    resistorBandHex(idx, slotIdx) {
      const S = window.BeakerResistorScanner;
      const key = this.resistorBandKey(idx, slotIdx);
      return (S && S.COLOR_BY_KEY[key] && S.COLOR_BY_KEY[key].hex) || "#7c3f1c";
    },

    resistorColorLabel(key) {
      return window.beakerT(`resistor.colors.${key}`);
    },

    resistorBandColorName(idx, slotIdx) {
      return this.resistorColorLabel(this.resistorBandKey(idx, slotIdx));
    },

    resistorSlotLabel(idx, slotIdx) {
      if (this.resistorBandModeFor(idx) === 5) {
        const keys = [
          "resistor.band_1",
          "resistor.band_2",
          "resistor.band_3_digit",
          "resistor.band_mult",
          "resistor.band_tol",
        ];
        return window.beakerT(keys[slotIdx] || "resistor.band_1");
      }
      const keys = [
        "resistor.band_1",
        "resistor.band_2",
        "resistor.band_mult",
        "resistor.band_tol",
      ];
      return window.beakerT(keys[slotIdx] || "resistor.band_1");
    },

    resistorSlotDisplayVal(idx, slotIdx) {
      const S = window.BeakerResistorScanner;
      if (!S) return "";
      const mode = this.resistorBandModeFor(idx);
      const key = this.resistorBandKey(idx, slotIdx);
      const c = S.COLOR_BY_KEY[key] || S.COLOR_BY_KEY.brown;
      const st = S.getSlotType(mode, slotIdx);
      if (st === "digit") return String(c.digit ?? 0);
      if (st === "mult") return S.formatMultiplier(c.mult ?? 1);
      return c.tol || "±5%";
    },

    resistorColorSlotHint(idx, colObj) {
      const S = window.BeakerResistorScanner;
      if (!S || !colObj) return "";
      const mode = this.resistorBandModeFor(idx);
      const slot = this.resistorActiveSlotFor(idx);
      const st = S.getSlotType(mode, slot);
      if (st === "digit") {
        if (slot === 0 && colObj.key === "black") return "—";
        return colObj.digit !== null ? String(colObj.digit) : "—";
      }
      if (st === "mult") {
        return colObj.mult !== null ? S.formatMultiplier(colObj.mult) : "—";
      }
      return colObj.tol || "—";
    },

    resistorSelectedBandCaption(idx) {
      const slot = this.resistorActiveSlotFor(idx);
      return window.beakerT("resistor.selected_band", {
        band: slot + 1,
        label: this.resistorSlotLabel(idx, slot),
      });
    },

    isResistorColorValid(idx, colorKey) {
      const S = window.BeakerResistorScanner;
      if (!S) return true;
      return S.isColorValidForSlot(
        colorKey,
        this.resistorBandModeFor(idx),
        this.resistorActiveSlotFor(idx)
      );
    },

    resistorCalcFor(idx) {
      const S = window.BeakerResistorScanner;
      const ra = this.ensureResistorAnalyzer(idx);
      if (!S || !ra) {
        return {
          ohms: 4700,
          tolerance: "±5%",
          formattedOhms: "4.7 kΩ",
          formattedValue: "4.7 kΩ ±5%",
          componentName: "4.7 kOhm Resistor",
          description: "",
          eSeries: { exact: true, series: "E24", nearestOhms: 4700 },
        };
      }
      return S.calculateFromBands(ra.bands, ra.bandMode, ra.bodyType);
    },

    resistorESeriesMessage(idx) {
      const S = window.BeakerResistorScanner;
      const info = this.resistorCalcFor(idx).eSeries;
      if (info.exact) {
        return window.beakerT("resistor.e_series_exact", { series: info.series });
      }
      return window.beakerT("resistor.e_series_nearest", {
        series: info.series,
        nearest: S ? S.formatOhms(info.nearestOhms) : String(info.nearestOhms),
      });
    },

    resistorSnapLabel(idx) {
      const S = window.BeakerResistorScanner;
      const info = this.resistorCalcFor(idx).eSeries;
      return window.beakerT("resistor.snap_nearest", {
        nearest: S ? S.formatOhms(info.nearestOhms) : String(info.nearestOhms),
      });
    },

    resistorScanStatusFor(idx) {
      const ra = this.ensureResistorAnalyzer(idx);
      return ra ? ra.scanStatus || "" : "";
    },

    setResistorActiveSlot(idx, slotIdx) {
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra) return;
      const mode = ra.bandMode === 5 ? 5 : 4;
      ra.activeSlot = Math.max(0, Math.min(mode - 1, Number(slotIdx) || 0));
      this.scheduleSaveState(false);
    },

    applyResistorCalcToItem(idx, clearBatchMsg = true) {
      const it = this.items[idx];
      const S = window.BeakerResistorScanner;
      if (!it || !S) return;
      const calc = this.resistorCalcFor(idx);
      it.value = calc.formattedValue;
      it.name = calc.componentName;
      it.description = calc.description;
      it.componentClass = "resistor";
      if (!it.package) {
        it.package = "Axial";
      }
      if (!it.categoryPath || it.categoryPath.trim().toLowerCase() === "electronics") {
        it.categoryPath = "Electronics > Resistors";
      }
      if (!it.footprint) {
        it.footprint = S.DEFAULT_AXIAL_FOOTPRINT;
        this.lookupForIndex(idx, it.footprint);
      }
      if (clearBatchMsg) {
        this.resistorBatchFeedback = "";
      }
      this.scheduleSaveState(false);
    },

    setResistorMode(idx, mode) {
      const S = window.BeakerResistorScanner;
      const ra = this.ensureResistorAnalyzer(idx);
      if (!S || !ra) return;
      const nextMode = mode === 5 ? 5 : 4;
      const prevOhms = this.resistorCalcFor(idx).ohms;
      ra.bandMode = nextMode;
      ra.bodyType = nextMode === 5 ? "metal" : "carbon";
      if (ra.activeSlot >= nextMode) {
        ra.activeSlot = nextMode - 1;
      }
      ra.bands = S.encodeOhmsToBands(prevOhms, nextMode, ra.bands);
      this.setColorBandsLocked(idx, true);
      this.applyResistorCalcToItem(idx);
    },

    toggleResistorBodyType(idx) {
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra) return;
      ra.bodyType = ra.bodyType === "metal" ? "carbon" : "metal";
      this.setColorBandsLocked(idx, true);
      this.applyResistorCalcToItem(idx);
    },

    flipResistorBands(idx) {
      const S = window.BeakerResistorScanner;
      const ra = this.ensureResistorAnalyzer(idx);
      if (!S || !ra) return;
      ra.bands = S.flipBands(ra.bands, ra.bandMode);
      this.setColorBandsLocked(idx, true);
      this.applyResistorCalcToItem(idx);
    },

    pickResistorBandColor(idx, colorKey) {
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra || !this.isResistorColorValid(idx, colorKey)) return;
      const slot = this.resistorActiveSlotFor(idx);
      const nextBands = ra.bands.slice();
      nextBands[slot] = colorKey;
      ra.bands = nextBands;
      const mode = ra.bandMode === 5 ? 5 : 4;
      ra.activeSlot = (slot + 1) % mode;
      this.setColorBandsLocked(idx, true);
      this.applyResistorCalcToItem(idx);
    },

    snapResistorToESeries(idx) {
      const S = window.BeakerResistorScanner;
      const ra = this.ensureResistorAnalyzer(idx);
      if (!S || !ra) return;
      const info = this.resistorCalcFor(idx).eSeries;
      if (info && info.nearestOhms > 0) {
        ra.bands = S.encodeOhmsToBands(info.nearestOhms, ra.bandMode, ra.bands);
        this.setColorBandsLocked(idx, true);
        this.applyResistorCalcToItem(idx);
      }
    },

    scanResistorItemCrop(idx, opts = {}) {
      const S = window.BeakerResistorScanner;
      const it = this.items[idx];
      if (!S || !it || !this.macroSourceImg || !this.macroImageLoaded) return false;
      if (!opts.forceOverrideLock && this.isColorBandsLocked(idx)) return false;
      const ra = this.ensureResistorAnalyzer(idx);
      if (!ra) return false;
      if (opts.forceOverrideLock) {
        this.setColorBandsLocked(idx, false);
      }

      const boxObj = this.activeBoxObjectFor(idx) || { x: 0, y: 0, w: 1, h: 1 };
      const previewCanvas = opts.renderPreview
        ? this.$el.querySelector(".resistor-scan-corridor-canvas")
        : null;

      let scan = S.scanResistorBoxCrop(this.macroSourceImg, boxObj, {
        previewCanvas,
        refineBody: true,
      });

      // On initial automatic scan of a multi-box resistor group, apply Majority Vote across all boxes
      if (
        !opts.singleActiveBox &&
        !opts.forceOverrideLock &&
        Array.isArray(it.boxes) &&
        it.boxes.length > 1 &&
        typeof S.majorityVoteResistors === "function"
      ) {
        const rawBoxScans = [];
        for (const b of it.boxes) {
          const bRes = S.scanResistorBoxCrop(this.macroSourceImg, b, { refineBody: true });
          if (bRes && bRes.detected) {
            rawBoxScans.push({ box: b, res: bRes });
          }
        }
        const rowMaj =
          rawBoxScans.length >= 2 && typeof S.resolveRowBodyMajority === "function"
            ? S.resolveRowBodyMajority(rawBoxScans.map((x) => x.res))
            : null;
        const boxScans = rawBoxScans.map(({ box, res }) => {
          if (rowMaj && (res.bodyType !== rowMaj.bodyType || res.bandMode !== rowMaj.bandMode)) {
            const forced = S.scanResistorBoxCrop(this.macroSourceImg, box, {
              refineBody: true,
              forcedBodyType: rowMaj.bodyType,
            });
            if (forced && forced.detected) return forced;
          }
          return res;
        });
        if (boxScans.length >= 2) {
          const voted = S.majorityVoteResistors(boxScans);
          scan = {
            ...scan,
            detected: true,
            bandMode: voted.bandMode,
            bodyType: voted.bodyType,
            bands: voted.bands.slice(),
            vertical: boxScans[0].vertical,
          };
        } else if (boxScans.length === 1 && !scan.detected) {
          scan = boxScans[0];
        }
      }

      ra.scannedOnce = true;
      if (scan.detected) {
        ra.bandMode = scan.bandMode;
        ra.bodyType = scan.bodyType;
        ra.bands = scan.bands.slice();
        ra.scanDetected = true;
        const calc = this.resistorCalcFor(idx);
        const orientText = scan.vertical
          ? window.beakerT("resistor.orient_vertical")
          : window.beakerT("resistor.orient_horizontal");
        const bandsStr = ra.bands
          .slice(0, ra.bandMode)
          .map((k) => this.resistorColorLabel(k))
          .join("–");
        ra.scanStatus = window.beakerT("resistor.scan_status_ok", {
          mode: ra.bandMode,
          orient: orientText,
          bands: bandsStr,
          value: calc.formattedValue,
        });
        if (opts.renderPreview && previewCanvas) {
          this.resistorScanPreviewVisible = true;
        }
        if (opts.applyToFields !== false) {
          this.applyResistorCalcToItem(idx, false);
        } else {
          this.scheduleSaveState(false);
        }
        return true;
      }

      ra.scanDetected = false;
      ra.scanStatus = window.beakerT("resistor.scan_status_few", {
        count: scan.segmentCount || 0,
      });
      if (opts.renderPreview && previewCanvas) {
        this.resistorScanPreviewVisible = true;
      }
      this.scheduleSaveState(false);
      return false;
    },

    rescanResistorCrop(idx) {
      this.setColorBandsLocked(idx, false);
      this.$nextTick(() => {
        this.scanResistorItemCrop(idx, {
          applyToFields: true,
          renderPreview: true,
          forceOverrideLock: true,
          singleActiveBox: true,
        });
      });
    },

    resistorItemIndices() {
      const indices = [];
      for (let i = 0; i < this.items.length; i++) {
        const it = this.items[i];
        if (!it || it.mergedIntoUid) continue;
        if (this.isIncluded(i) && this.isResistorItem(i)) {
          indices.push(i);
        }
      }
      return indices;
    },

    resistorItemCount() {
      return this.resistorItemIndices().length;
    },

    applyAllResistorsLabel() {
      return window.beakerT("resistor.apply_all_resistors_btn", {
        count: this.resistorItemCount(),
      });
    },

    mergeResistorsGroupLabel() {
      return window.beakerT("resistor.merge_resistors_group_btn", {
        count: this.resistorItemCount(),
      });
    },

    showResistorBatchFeedback(msg) {
      this.resistorBatchFeedback = msg;
      if (this._resistorFeedbackTimer) {
        clearTimeout(this._resistorFeedbackTimer);
      }
      this._resistorFeedbackTimer = setTimeout(() => {
        this.resistorBatchFeedback = "";
        this._resistorFeedbackTimer = null;
      }, 4500);
    },

    applyToAllResistors(sourceIdx = this.currentIndex) {
      const src = this.items[sourceIdx];
      if (!src) return;
      const srcRa = this.ensureResistorAnalyzer(sourceIdx);
      const calc = this.resistorCalcFor(sourceIdx);
      if (!src.value) {
        this.applyResistorCalcToItem(sourceIdx, false);
      }
      const indices = this.resistorItemIndices();
      if (indices.length <= 1) return;

      indices.forEach((i) => {
        const target = this.items[i];
        if (!target) return;
        target.value = src.value || calc.formattedValue;
        target.name = src.name || calc.componentName;
        target.description = src.description || calc.description;
        target.categoryPath = src.categoryPath || "Electronics > Resistors";
        target.isNewCategory = Boolean(src.isNewCategory);
        target.package = src.package || "Axial";
        target.componentClass = "resistor";
        if (src.footprint) {
          target.footprint = src.footprint;
          target.imageUrl = src.imageUrl || "";
          target.library = src.library || "";
          this.itemFootprints = {
            ...this.itemFootprints,
            [i]: {
              id: target.footprint,
              imageUrl: target.imageUrl,
              library: target.library,
            },
          };
        }
        if (srcRa) {
          target.resistorAnalyzer = {
            bandMode: srcRa.bandMode,
            bodyType: srcRa.bodyType,
            bands: srcRa.bands.slice(),
            activeSlot: srcRa.activeSlot,
            scannedOnce: true,
            scanStatus: srcRa.scanStatus,
            scanDetected: srcRa.scanDetected,
            color_bands_locked: true,
          };
        }
        this.setColorBandsLocked(i, true);
      });

      this.showResistorBatchFeedback(
        window.beakerT("resistor.batch_applied_feedback", {
          value: src.value || calc.formattedValue,
          count: indices.length,
        })
      );
      this.scheduleSaveState(true);
    },

    mergeResistorsAsGroup(sourceIdx = this.currentIndex) {
      const indices = this.resistorItemIndices();
      if (indices.length <= 1) return;

      const src = this.items[sourceIdx] || this.items[indices[0]];
      if (!src) return;
      if (!src.value) {
        this.applyResistorCalcToItem(sourceIdx, false);
      }
      const srcRa = this.ensureResistorAnalyzer(sourceIdx);
      const calc = this.resistorCalcFor(sourceIdx);

      const anchorIdx = indices.includes(sourceIdx) ? sourceIdx : indices[0];
      const anchor = this.items[anchorIdx];
      if (!anchor) return;

      let totalQty = 0;
      const mergedBoxes = [];
      indices.forEach((i) => {
        const it = this.items[i];
        if (!it) return;
        totalQty += Math.max(1, Number(it.quantity) || 1);
        if (Array.isArray(it.boxes)) {
          it.boxes.forEach((b, bLocalIdx) => {
            mergedBoxes.push(
              this.normalizeInspectorBox(
                { ...b, id: `box-merged-${anchor.uid}-${mergedBoxes.length}` },
                `box-merged-${anchor.uid}-${bLocalIdx}`
              )
            );
          });
        }
      });

      anchor.included = true;
      anchor.mergedIntoUid = "";
      anchor.quantity = totalQty;
      anchor.value = src.value || calc.formattedValue;
      anchor.name = src.name || calc.componentName;
      anchor.description = src.description || calc.description;
      anchor.categoryPath = src.categoryPath || "Electronics > Resistors";
      anchor.package = src.package || "Axial";
      anchor.componentClass = "resistor";
      if (src.footprint) {
        anchor.footprint = src.footprint;
        anchor.imageUrl = src.imageUrl || "";
        anchor.library = src.library || "";
        this.itemFootprints = {
          ...this.itemFootprints,
          [anchorIdx]: {
            id: anchor.footprint,
            imageUrl: anchor.imageUrl,
            library: anchor.library,
          },
        };
      }
      const mergedLocked = this.isColorBandsLocked(sourceIdx);
      if (srcRa) {
        anchor.resistorAnalyzer = {
          bandMode: srcRa.bandMode,
          bodyType: srcRa.bodyType,
          bands: srcRa.bands.slice(),
          activeSlot: srcRa.activeSlot,
          scannedOnce: true,
          scanStatus: srcRa.scanStatus,
          scanDetected: srcRa.scanDetected,
          color_bands_locked: mergedLocked,
        };
      }
      anchor.boxes = mergedBoxes;
      this.setColorBandsLocked(anchorIdx, mergedLocked);

      const dynamicToRemove = [];
      indices.forEach((i) => {
        if (i === anchorIdx) return;
        if (i >= this.initialServerCount) {
          dynamicToRemove.push(i);
        } else {
          const ghost = this.items[i];
          if (ghost) {
            ghost.included = false;
            ghost.mergedIntoUid = anchor.uid;
            ghost.boxes = [];
          }
          this.excludedMap = { ...this.excludedMap, [i]: true };
        }
      });

      let adjustedAnchorIdx = anchorIdx;
      dynamicToRemove
        .sort((a, b) => b - a)
        .forEach((remIdx) => {
          this.items.splice(remIdx, 1);
          if (remIdx < adjustedAnchorIdx) {
            adjustedAnchorIdx--;
          }
        });

      this.batchTotal = this.items.length;
      this.selectItem(adjustedAnchorIdx);
      this.showResistorBatchFeedback(
        window.beakerT("resistor.batch_merged_feedback", { count: totalQty })
      );
      this.scheduleSaveState(true);
    },

    serializeInspectorState() {
      return {
        jobId: this.jobId,
        userId: this.userId,
        updatedAt: Date.now(),
        activeDomain: this.activeDomain || "electronics",
        saveAsCollection: Boolean(this.saveAsCollection),
        collectionName: this.collectionName || "",
        collectionParentLocationId: String(this.collectionParentLocationId ?? ""),
        currentIndex: this.currentIndex,
        stageViewMode: this.stageViewMode,
        drawBoxMode: Boolean(this.drawBoxMode),
        macroRotation: Number(this.macroRotation) || 0,
        macroHighContrast: Boolean(this.macroHighContrast),
        ocrApplyTarget: this.ocrApplyTarget === "mpn" ? "mpn" : "both",
        boxCursorByUid: { ...(this.boxCursorByUid || {}) },
        uidSeq: Number(this.uidSeq) || 0,
        contributeToPartlens: Boolean(this.contributeToPartlens),
        errorBannerDismissed: Boolean(this.errorBannerDismissed),
        inspectorScrollTop: Number(this.inspectorScrollTop) || 0,
        stageViewport: {
          zoomScale: Number(this.stageViewport && this.stageViewport.zoomScale) || 1,
          panRatioX: Number(this.stageViewport && this.stageViewport.panRatioX) || 0,
          panRatioY: Number(this.stageViewport && this.stageViewport.panRatioY) || 0,
          focusedBoxIdx:
            this.stageViewport && typeof this.stageViewport.focusedBoxIdx === "number"
              ? this.stageViewport.focusedBoxIdx
              : null,
          groupCursorMap: {
            ...((this.stageViewport && this.stageViewport.groupCursorMap) || {}),
          },
        },
        items: this.items.map((it) => ({
          uid: it.uid,
          included: Boolean(it.included),
          isManualBox: Boolean(it.isManualBox),
          isSplitChild: Boolean(it.isSplitChild),
          cropError: it.cropError || "",
          cropTelemetry: it.cropTelemetry || "",
          accordionOpen: Boolean(it.accordionOpen),
          pluginType: it.pluginType || this.activeDomain || "electronics",
          fillLevel: it.fillLevel || "FULL",
          thread: it.thread || "",
          length: it.length || "",
          standard: it.standard || "",
          material: it.material || "",
          headType: it.headType || "",
          drive: it.drive || "",
          categorySlug: it.categorySlug || "",
          suggestedCategoryEn: it.suggestedCategoryEn || "",
          suggestedCategoryDe: it.suggestedCategoryDe || "",
          name: it.name || "",
          mpn: it.mpn || "",
          quantity:
            typeof it.quantity === "number" && Number.isFinite(it.quantity)
              ? it.quantity
              : Number.isFinite(Number(it.quantity))
                ? Number(it.quantity)
                : 0,
          quantityManualOverride: Boolean(it.quantityManualOverride),
          categoryPath: it.categoryPath || "Electronics",
          isNewCategory: Boolean(it.isNewCategory),
          approveNewCategory: it.approveNewCategory !== false,
          storageLocationId: String(it.storageLocationId ?? ""),
          footprint: it.footprint || "",
          imageUrl: it.imageUrl || "",
          library: it.library || "",
          description: it.description || "",
          value: it.value || "",
          package: it.package || "",
          manufacturer: it.manufacturer || "",
          voltage: it.voltage || "",
          minQuantity:
            typeof it.minQuantity === "number" ? it.minQuantity : Number(it.minQuantity) || 0,
          unit: it.unit || "pcs",
          datasheetUrl: it.datasheetUrl || "",
          componentClass: it.componentClass || "",
          mergedIntoUid: it.mergedIntoUid || "",
          color_bands_locked: Boolean(
            it.color_bands_locked || (it.resistorAnalyzer && it.resistorAnalyzer.color_bands_locked)
          ),
          resistorAnalyzer: it.resistorAnalyzer ? { ...it.resistorAnalyzer, bands: [...(it.resistorAnalyzer.bands || [])] } : null,
          ocrText: it.ocrText || it.detected_ocr || "",
          detected_ocr: it.ocrText || it.detected_ocr || "",
          boxes: Array.isArray(it.boxes)
            ? it.boxes.map((b, bIdx) => this.normalizeInspectorBox(b, `box-${it.uid}-${bIdx}`))
            : [],
        })),
      };
    },

    isAiAnalyzing() {
      return Boolean(
        this.aiJobRunning ||
          (this.$el && this.$el.classList && this.$el.classList.contains("is-ai-analyzing"))
      );
    },

    persistLocalSnapshot() {
      if (!this.inspectorHydrated || this.isDismissing || !this.jobId || this.isAiAnalyzing()) {
        return null;
      }
      const snap = this.serializeInspectorState();
      try {
        localStorage.setItem(
          window.beakerInspectorStorageKey(this.userId),
          JSON.stringify(snap)
        );
      } catch (_err) {
        // Ignore storage quota / private kiosk restriction
      }
      return snap;
    },

    async syncStateToServer(useBeacon = false) {
      if (
        !this.inspectorHydrated ||
        this.isDismissing ||
        this.isSubmitting ||
        !this.jobId ||
        this.isAiAnalyzing()
      ) {
        return;
      }
      const snap = this.persistLocalSnapshot();
      if (!snap) return;
      const url = `/items/capture/jobs/${encodeURIComponent(this.jobId)}/state`;
      const bodyStr = JSON.stringify(snap);
      if (useBeacon && navigator && typeof navigator.sendBeacon === "function") {
        try {
          const blob = new Blob([bodyStr], { type: "application/json" });
          if (navigator.sendBeacon(url, blob)) {
            return;
          }
        } catch (_err) {}
      }
      try {
        await fetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: bodyStr,
          keepalive: Boolean(useBeacon),
        });
      } catch (_err) {
        // LocalStorage retains full snapshot offline
      }
    },

    scheduleSaveState(immediateRemote = false) {
      if (!this.inspectorHydrated || this.isDismissing || !this.jobId) return;
      queueMicrotask(() => {
        if (!this.inspectorHydrated || this.isDismissing || !this.jobId) return;
        this.persistLocalSnapshot();
        if (this.saveTimer) {
          clearTimeout(this.saveTimer);
          this.saveTimer = null;
        }
        if (immediateRemote) {
          this.syncStateToServer(false);
        } else {
          this.saveTimer = setTimeout(() => {
            this.saveTimer = null;
            this.syncStateToServer(false);
          }, 300);
        }
      });
    },

    clearPersistedState() {
      this.isDismissing = true;
      if (this.saveTimer) {
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
      }
      window.beakerClearCaptureInspectorState(this.userId);
    },

    syncReanalyzeHiddenFields() {
      const promptEl = document.getElementById("inspector-ai-prompt-hidden");
      if (promptEl) promptEl.value = this.aiPromptHint || "";
      const locEl = document.getElementById("inspector-ai-loc-hidden");
      if (locEl) {
        const curLoc =
          this.items[this.currentIndex] && this.items[this.currentIndex].storageLocationId;
        locEl.value = curLoc || this.preselectedLocationId || "";
      }
      const provEl = document.getElementById("inspector-ai-provider-override");
      if (provEl) provEl.value = this.reanalyzeProvider || "";
      const modelEl = document.getElementById("inspector-ai-model-override");
      if (modelEl) modelEl.value = this.reanalyzeModel || "";
    },

    discardPreScanForFullAi() {
      this.syncReanalyzeHiddenFields();
      this.clearPersistedState();
      this.errorBannerDismissed = false;
      this.syncErrorBannerDomState();
      this.drawBoxMode = false;
      this.detections = [];
      for (const it of this.items) {
        if (it && Array.isArray(it.boxes)) {
          it.boxes = [];
        }
      }
    },

    reanalyzeOverwriteWarningText() {
      const boxCnt = this.totalBoxCount();
      if (boxCnt > 0) {
        return window.beakerT("capture.reanalyze_confirm_warn_boxes", { count: boxCnt });
      }
      return window.beakerT("capture.reanalyze_confirm_warn_draft");
    },

    async loadReanalyzeModels(providerVal) {
      const prov = String(providerVal || this.reanalyzeProvider || "openai_compatible").trim();
      this.reanalyzeProvider = prov;
      this.reanalyzeModelsLoading = true;
      try {
        const resp = await fetch(`/items/capture/llm-models?provider=${encodeURIComponent(prov)}`);
        if (!resp.ok) return;
        const data = await resp.json();
        if (Array.isArray(data.models) && data.models.length > 0) {
          this.reanalyzeModels = data.models;
          if (!this.reanalyzeModel || !data.models.includes(this.reanalyzeModel)) {
            this.reanalyzeModel = data.selected_model || data.models[0];
          }
        }
      } catch (_err) {
        // Keep initial fallback models when offline
      } finally {
        this.reanalyzeModelsLoading = false;
      }
    },

    openReanalyzeConfirm() {
      this.aiNoteOpen = false;
      const dlg = this.$refs && this.$refs.reanalyzeConfirmDialog;
      if (dlg && typeof dlg.showModal === "function" && !dlg.open) {
        dlg.showModal();
      }
      this.loadReanalyzeModels(this.reanalyzeProvider);
    },

    closeReanalyzeConfirm() {
      const dlg = this.$refs && this.$refs.reanalyzeConfirmDialog;
      if (dlg && dlg.open && typeof dlg.close === "function") {
        dlg.close();
      }
    },

    syncErrorBannerDomState() {
      if (typeof document !== "undefined" && typeof document.getElementById === "function") {
        const fb = document.getElementById("capture-ai-fallback-banner");
        if (fb && typeof fb.setAttribute === "function") {
          fb.setAttribute("data-error-dismissed", this.errorBannerDismissed ? "true" : "false");
        }
      }
      if (typeof window !== "undefined" && typeof window.syncGuruMeditationBar === "function") {
        window.syncGuruMeditationBar();
        if (typeof this.$nextTick === "function") {
          this.$nextTick(() => {
            if (typeof window.syncGuruMeditationBar === "function") {
              window.syncGuruMeditationBar();
            }
          });
        }
      }
    },

    dismissErrorBanner() {
      this.errorBannerDismissed = true;
      this.syncErrorBannerDomState();
      this.scheduleSaveState(false);
    },

    restoreErrorBanner() {
      this.errorBannerDismissed = false;
      this.syncErrorBannerDomState();
      this.scheduleSaveState(false);
    },

    onFallbackRetryClick(event) {
      if (this.totalBoxCount() > 0) {
        if (event && typeof event.preventDefault === "function") event.preventDefault();
        if (event && typeof event.stopPropagation === "function") event.stopPropagation();
        this.openReanalyzeConfirm();
        return;
      }
      this.discardPreScanForFullAi();
    },

    confirmFullAiReanalyze() {
      this.closeReanalyzeConfirm();
      this.discardPreScanForFullAi();
    },

    triggerConfirmReanalyzeBtn() {
      const btn =
        (this.$el && this.$el.querySelector("#confirm-reanalyze-ai-btn")) ||
        document.getElementById("confirm-reanalyze-ai-btn");
      if (btn) btn.click();
    },

    triggerFullAiReanalyze() {
      this.openReanalyzeConfirm();
    },

    onReviewFormSubmit() {
      this.isSubmitting = true;
      if (this.saveTimer) {
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
      }
      this.persistLocalSnapshot();
    },

    onAccordionToggle(idx, isOpen) {
      if (this.items[idx]) {
        const nextOpen = Boolean(isOpen);
        if (Boolean(this.items[idx].accordionOpen) !== nextOpen) {
          this.items[idx].accordionOpen = nextOpen;
          this.scheduleSaveState(false);
        }
      }
    },

    onDetailsCaptureToggle(event) {
      if (!this.inspectorHydrated) return;
      const tgt = event && event.target;
      if (!tgt || !tgt.classList || !tgt.classList.contains("inspector-accordion")) return;
      const allAccordions = Array.from(this.$el.querySelectorAll("details.inspector-accordion"));
      const idx = allAccordions.indexOf(tgt);
      if (idx >= 0) {
        this.onAccordionToggle(idx, Boolean(tgt.open));
      }
    },

    syncAccordionDomState() {
      const allAccordions = Array.from(this.$el.querySelectorAll("details.inspector-accordion"));
      allAccordions.forEach((el, idx) => {
        if (this.items[idx]) {
          el.open = Boolean(this.items[idx].accordionOpen);
        }
      });
    },

    onInspectorScroll(event) {
      if (!this.inspectorHydrated) return;
      const el = event && event.target ? event.target : this.$refs.inspectorScrollEl;
      if (!el) return;
      this.inspectorScrollTop = Math.max(0, Math.round(el.scrollTop || 0));
      this.scheduleSaveState(false);
    },

    onStageViewportChange(vp) {
      if (!vp || typeof vp !== "object") return;
      this.stageViewport = {
        zoomScale: Number(vp.zoomScale) || 1,
        panRatioX: Number(vp.panRatioX) || 0,
        panRatioY: Number(vp.panRatioY) || 0,
        focusedBoxIdx: typeof vp.focusedBoxIdx === "number" ? vp.focusedBoxIdx : null,
        groupCursorMap: { ...(vp.groupCursorMap || {}) },
      };
      this.scheduleSaveState(false);
    },

    applySavedSnapshot(snap) {
      if (!snap || typeof snap !== "object") return;
      if (typeof snap.errorBannerDismissed === "boolean") {
        this.errorBannerDismissed = snap.errorBannerDismissed;
        this.syncErrorBannerDomState();
      }
      if (Array.isArray(snap.items) && snap.items.length > 0) {
        const map = {};
        const excluded = {};
        this.items = snap.items.map((it, idx) => {
          const rawBoxes = Array.isArray(it.boxes) ? it.boxes : [];
          const normBoxes = rawBoxes.map((b, bIdx) =>
            this.normalizeInspectorBox(b, `box-saved-${idx}-${bIdx}`)
          );
          const included = it.included !== false;
          if (!included) excluded[idx] = true;
          map[idx] = {
            id: it.footprint || "",
            imageUrl: it.imageUrl || "",
            library: it.library || "",
          };
          const qtyNum = Number(it.quantity);
          return {
            uid: it.uid || `item-${idx}`,
            included,
            isManualBox: Boolean(it.isManualBox),
            isSplitChild: Boolean(it.isSplitChild),
            analyzingCrop: false,
            cropError: it.cropError || "",
            cropTelemetry: it.cropTelemetry || "",
            accordionOpen: Boolean(it.accordionOpen),
            pluginType:
              it.pluginType ||
              this.inferPluginTypeFromCategory(it.categoryPath, it.categorySlug) ||
              snap.activeDomain ||
              "electronics",
            fillLevel: it.fillLevel || "FULL",
            thread: it.thread ?? "",
            length: it.length ?? "",
            standard: it.standard ?? "",
            material: it.material ?? "",
            headType: it.headType ?? "",
            drive: it.drive ?? "",
            categorySlug: it.categorySlug ?? "",
            suggestedCategoryEn: it.suggestedCategoryEn ?? "",
            suggestedCategoryDe: it.suggestedCategoryDe ?? "",
            name: it.name ?? "",
            mpn: it.mpn ?? "",
            quantity: Number.isFinite(qtyNum) && qtyNum >= 0 ? qtyNum : 1,
            quantityManualOverride: Boolean(it.quantityManualOverride),
            categoryPath: it.categoryPath || "Electronics",
            isNewCategory: Boolean(it.isNewCategory),
            approveNewCategory: it.approveNewCategory !== false,
            storageLocationId: String(it.storageLocationId ?? ""),
            footprint: it.footprint || "",
            imageUrl: it.imageUrl || "",
            library: it.library || "",
            description: it.description ?? "",
            value: it.value ?? "",
            package: it.package ?? "",
            manufacturer: it.manufacturer ?? "",
            voltage: it.voltage ?? "",
            minQuantity:
              typeof it.minQuantity === "number" && Number.isFinite(it.minQuantity)
                ? it.minQuantity
                : 2,
            unit: it.unit || "pcs",
            datasheetUrl: it.datasheetUrl ?? "",
            componentClass: it.componentClass ?? "",
            mergedIntoUid: it.mergedIntoUid || "",
            color_bands_locked: Boolean(
              it.color_bands_locked || (it.resistorAnalyzer && it.resistorAnalyzer.color_bands_locked)
            ),
            resistorAnalyzer: this.buildInitialResistorAnalyzer(it),
            ocrText: it.ocrText ?? it.detected_ocr ?? "",
            detected_ocr: it.ocrText ?? it.detected_ocr ?? "",
            boxes: normBoxes,
          };
        });
        this.itemFootprints = map;
        this.excludedMap = excluded;
        this.batchTotal = this.items.length;
        if (map[0]) {
          this.footprintValue = map[0].id || "";
          this.previewImageUrl = map[0].imageUrl || "";
          this.previewLibrary = map[0].library || "";
        }
      }

      const maxIdx = Math.max(0, this.items.length - 1);
      this.currentIndex = Math.max(0, Math.min(maxIdx, Number(snap.currentIndex) || 0));
      this.activeGroup = this.currentIndex + 1;
      if (typeof snap.activeDomain === "string" && snap.activeDomain) {
        this.activeDomain = snap.activeDomain;
      } else if (this.items[this.currentIndex]) {
        this.activeDomain = this.effectivePluginType(this.currentIndex);
      }
      if (typeof snap.saveAsCollection === "boolean") {
        this.saveAsCollection = snap.saveAsCollection;
      }
      if (typeof snap.collectionName === "string") {
        this.collectionName = snap.collectionName;
      }
      if (snap.collectionParentLocationId !== undefined) {
        this.collectionParentLocationId = String(snap.collectionParentLocationId ?? "");
      }
      this.stageViewMode = snap.stageViewMode === "loupe" ? "loupe" : "overview";
      this.drawBoxMode = Boolean(snap.drawBoxMode) && this.stageViewMode === "overview";
      this.macroRotation = (((Number(snap.macroRotation) || 0) % 360) + 360) % 360;
      this.macroHighContrast = Boolean(snap.macroHighContrast);
      this.ocrApplyTarget = snap.ocrApplyTarget === "mpn" ? "mpn" : "both";
      if (snap.boxCursorByUid && typeof snap.boxCursorByUid === "object") {
        this.boxCursorByUid = { ...snap.boxCursorByUid };
      }
      this.uidSeq = Math.max(this.uidSeq, Number(snap.uidSeq) || 0);
      this.contributeToPartlens = snap.contributeToPartlens !== false;
      this.inspectorScrollTop = Math.max(0, Number(snap.inspectorScrollTop) || 0);
      if (snap.stageViewport && typeof snap.stageViewport === "object") {
        this.stageViewport = {
          zoomScale: Number(snap.stageViewport.zoomScale) || 1,
          panRatioX: Number(snap.stageViewport.panRatioX) || 0,
          panRatioY: Number(snap.stageViewport.panRatioY) || 0,
          focusedBoxIdx:
            typeof snap.stageViewport.focusedBoxIdx === "number"
              ? snap.stageViewport.focusedBoxIdx
              : null,
          groupCursorMap: { ...(snap.stageViewport.groupCursorMap || {}) },
        };
      }
    },

    get totalItems() {
      return this.items.length > 0 ? this.items.length : this.batchTotal;
    },

    get selectedBatchCount() {
      if (this.items.length > 0) {
        return this.items.filter((it) => Boolean(it.included)).length;
      }
      let cnt = 0;
      for (let i = 0; i < this.batchTotal; i++) {
        if (!this.excludedMap[i]) cnt++;
      }
      return cnt;
    },

    dynamicItems() {
      return this.items.slice(this.initialServerCount);
    },

    fieldName(base, idx) {
      return (this.totalItems > 1 || this.saveAsCollection) ? `${base}__${idx}` : base;
    },

    itemField(idx, key) {
      const it = this.items[idx];
      return it && key in it ? it[key] : "";
    },

    effectiveOcrFor(idx) {
      const it = this.items[idx];
      if (!it) return "";
      const direct = String(it.ocrText || it.detected_ocr || "").trim();
      if (direct) return direct;
      if (Array.isArray(it.boxes) && it.boxes.length > 0) {
        const b = it.boxes[this.activeBoxIndexFor(idx)] || it.boxes[0];
        if (b && typeof b.ocr === "string" && b.ocr.trim()) {
          return b.ocr.trim();
        }
      }
      return "";
    },

    isOcrCollapsible(idx) {
      const raw = this.effectiveOcrFor(idx);
      return raw.length > 80 || /[\r\n]/.test(raw);
    },

    isOcrExpanded(idx) {
      return Boolean(this.ocrExpandedMap[idx]);
    },

    toggleOcrExpanded(idx) {
      this.ocrExpandedMap = {
        ...this.ocrExpandedMap,
        [idx]: !this.ocrExpandedMap[idx],
      };
    },

    isOcrPillsExpanded(idx) {
      return Boolean(this.ocrPillsExpandedMap[idx]);
    },

    toggleOcrPillsExpanded(idx) {
      this.ocrPillsExpandedMap = {
        ...this.ocrPillsExpandedMap,
        [idx]: !this.ocrPillsExpandedMap[idx],
      };
    },

    scoreOcrToken(tok, isExpanded = false) {
      let score = isExpanded ? 50 : 0;
      if (
        /(?:\d+(?:\.\d+)?\s*(?:GHz|MHz|kHz|dBm|mA|mV)|^802\.11|\b(?:GHz|dBm)$)/i.test(tok) ||
        /^(?:FCC|CE|ROHS|WIFI|ISM|VER)$/i.test(tok)
      ) {
        score -= 25;
      } else if (/^[a-z]+$/.test(tok) || /^\d+(?:\.\d+)+$/.test(tok)) {
        score -= 15;
      } else if (/^(?:\d[A-Z]\d{3,4}[A-Z]?|(?:19|20)\d{2})$/.test(tok)) {
        score -= 12;
      } else if (
        tok.length >= 5 &&
        /[A-Za-z]/.test(tok) &&
        /\d/.test(tok) &&
        /^(?:[A-Za-z]|[12]N\d)/.test(tok)
      ) {
        score += 24;
      } else if (tok.length >= 5 && /[A-Za-z]{3,}/.test(tok)) {
        score += 18;
      }
      score += Math.min(tok.length, 20);
      return score;
    },

    parseOcrTokens(rawText) {
      const raw = String(rawText || "").trim();
      if (!raw) return [];
      const rawParts = raw.split(/\s+/).filter(Boolean);
      if (!rawParts.length) return [];

      const pinoutNoise = new Set([
        "GND", "VIN", "VCC", "VDD", "VSS", "3V3", "3.3V", "5.0V",
        "RST", "RESET", "RES", "AREF", "IOREF", "AGND", "DGND", "PGND",
        "VBAT", "VBUS", "VOUT", "RAW", "RXD", "TXD", "RX0", "TX0",
        "RX1", "TX1", "RX2", "TX2", "SDA", "SCL", "SCK", "SCLK",
        "MISO", "MOSI", "CSN", "IRQ", "CMD", "CLK", "SD0", "SD1",
        "SD2", "SD3", "SHD", "SWP", "CSC", "ADC", "ADC0", "DAC1",
        "DAC2", "SVP", "SVN", "RSV", "BOOT", "FLASH", "WAKE",
        "MODEL", "VERSION", "VENDOR",
      ]);

      const seen = new Set();
      const candidates = [];
      let seq = 0;

      const pushCandidate = (val, isExpanded = false) => {
        const cleanVal = String(val || "")
          .replace(/^[,;|:()[\]]+|[,;|:()[\]]+$/g, "")
          .trim();
        if (!cleanVal || cleanVal.length < 3) return;
        const norm = cleanVal.toUpperCase();
        if (pinoutNoise.has(norm)) return;
        if (/^(?:GPIO\d{1,2}|IO\d{1,2}|D1[0-9]|D[2-5][0-9]|A1[0-5]|PIN\d{1,2})$/i.test(cleanVal)) {
          return;
        }
        if (!seen.has(norm)) {
          seen.add(norm);
          candidates.push({
            tok: cleanVal,
            score: this.scoreOcrToken(cleanVal, isExpanded),
            order: seq++,
          });
        }
      };

      rawParts.forEach((part) => {
        let trimmed = part.replace(/^[,;|()[\]]+|[,;|()[\]]+$/g, "").trim();
        if (!trimmed) return;
        // Skip pure label keywords ending with a colon (e.g. MODEL:, VERSION:, ID:, VENDOR:)
        if (/^[A-Za-z][A-Za-z0-9_/-]*:$/.test(trimmed)) return;
        // Strip inline label prefixes like MODEL:ESP8266MOD -> ESP8266MOD
        trimmed = trimmed.replace(
          /^(?:MODEL|VERSION|VER|REV|ID|FCC[-_]?ID|CMIIT[-_]?ID|VENDOR|MFR|ISM|PA|TYPE|P\/?N|S\/?N):+/i,
          ""
        );
        const cleanTok = trimmed.replace(/^[,;|:()[\]]+|[,;|:()[\]]+$/g, "").trim();
        if (!cleanTok || cleanTok.length < 3) return;

        const tiMatch = cleanTok.match(
          /^L(0(?:6[124]|7[124]|8[124])(?:C|CP|CD|CDR|CN|IP|ID|IDR|IN|I|P|D|DR|N|AC|ACP|ACD|ACDR|BC|BCP)?|431(?:C|CP|CLP|I|ILP|LP|A|ACLP)?)$/i
        );
        if (tiMatch) {
          pushCandidate(`TL${tiMatch[1].toUpperCase()}`, true);
        }
        pushCandidate(cleanTok, false);
      });

      candidates.sort((a, b) => b.score - a.score || a.order - b.order);

      const tokens = candidates.map((entry, i) => ({
        key: `tok-${i}-${entry.tok}`,
        value: entry.tok,
        label: entry.tok,
        isFull: false,
      }));

      if (candidates.length > 1) {
        const fullSingleLine = raw.replace(/\s+/g, " ").trim();
        if (
          fullSingleLine &&
          fullSingleLine.length <= 60 &&
          !seen.has(fullSingleLine.toUpperCase())
        ) {
          tokens.push({
            key: `full-${fullSingleLine}`,
            value: fullSingleLine,
            label: fullSingleLine,
            isFull: true,
          });
        }
      }
      return tokens;
    },

    ocrTokensFor(idx) {
      return this.parseOcrTokens(this.effectiveOcrFor(idx));
    },

    visibleOcrTokensFor(idx) {
      const all = this.ocrTokensFor(idx);
      if (this.isOcrPillsExpanded(idx)) return all;
      return all.slice(0, this.ocrMaxVisiblePills);
    },

    hiddenOcrTokenCountFor(idx) {
      const all = this.ocrTokensFor(idx);
      return Math.max(0, all.length - this.ocrMaxVisiblePills);
    },

    formatMorePillsLabel(idx, templateStr) {
      const count = this.hiddenOcrTokenCountFor(idx);
      return String(templateStr || "+{count}").replace("{count}", String(count));
    },

    toggleOcrApplyTarget() {
      this.ocrApplyTarget = this.ocrApplyTarget === "mpn" ? "both" : "mpn";
      if (typeof this.scheduleSaveState === "function") {
        this.scheduleSaveState(false);
      }
    },

    applyOcrToken(idx, tokenValue) {
      const it = this.items[idx];
      const clean = String(tokenValue || "").trim();
      if (!it || !clean) return;
      if (this.isFastenersItem(idx)) {
        it.name = clean;
      } else {
        it.mpn = clean;
        if (this.ocrApplyTarget !== "mpn") {
          it.name = clean;
        }
      }
      if (typeof this.scheduleSaveState === "function") {
        this.scheduleSaveState(false);
      }
    },

    isOcrTokenApplied(idx, tokenValue) {
      const it = this.items[idx];
      const clean = String(tokenValue || "").trim();
      if (!it || !clean) return false;
      if (this.isFastenersItem(idx)) {
        return String(it.name || "").trim() === clean;
      }
      if (this.ocrApplyTarget === "mpn") {
        return String(it.mpn || "").trim() === clean;
      }
      return String(it.name || "").trim() === clean && String(it.mpn || "").trim() === clean;
    },

    isIncluded(idx) {
      if (this.items[idx]) {
        return Boolean(this.items[idx].included);
      }
      return !this.excludedMap[idx];
    },

    toggleBatchItem(idx) {
      if (this.items[idx]) {
        this.items[idx].included = !this.items[idx].included;
      }
      this.excludedMap = { ...this.excludedMap, [idx]: !this.excludedMap[idx] };
      this.scheduleSaveState(false);
    },

    selectAllBatch() {
      this.items.forEach((it) => {
        if (!it.mergedIntoUid) {
          it.included = true;
        }
      });
      const nextExcluded = {};
      this.items.forEach((it, idx) => {
        if (it && it.mergedIntoUid) {
          nextExcluded[idx] = true;
        }
      });
      this.excludedMap = nextExcluded;
      this.scheduleSaveState(false);
    },

    deselectAllBatch() {
      this.items.forEach((it) => {
        it.included = false;
      });
      const next = {};
      for (let i = 0; i < this.totalItems; i++) {
        next[i] = true;
      }
      this.excludedMap = next;
      this.scheduleSaveState(false);
    },

    selectItem(idx) {
      const total = this.totalItems;
      const clamped = Math.max(0, Math.min(total - 1, Number(idx) || 0));
      const changed = this.currentIndex !== clamped || this.fullImageSelected;
      this.fullImageSelected = false;
      this.currentIndex = clamped;
      this.activeGroup = clamped + 1;
      this.activeDomain = this.effectivePluginType(clamped);
      if (changed) {
        this.closeCategoryDropdown();
        this.macroRotation = 0;
        this.resistorScanPreviewVisible = false;
        this.resetLoupeViewportState();
      }
      this.$nextTick(() => {
        this.lockInspectorViewportScroll();
        this.renderMacroCrop();
        this.scrollActivePillIntoView();
        if (
          this.macroImageLoaded &&
          this.isResistorItem(clamped) &&
          this.items[clamped] &&
          (!this.items[clamped].resistorAnalyzer || !this.items[clamped].resistorAnalyzer.scannedOnce)
        ) {
          this.scanResistorItemCrop(clamped, { applyToFields: true, renderPreview: false });
        }
      });
      window.dispatchEvent(
        new CustomEvent("beaker-stage-select-group", {
          detail: { group: this.activeGroup, box: this.currentMacroBox() },
        })
      );
      this.scheduleSaveState(false);
    },

    lockInspectorViewportScroll() {
      const stage = this.$refs && this.$refs.inspectorStageEl;
      if (stage) {
        if (stage.scrollTop) stage.scrollTop = 0;
        if (stage.scrollLeft) stage.scrollLeft = 0;
      }
      const well = this.$refs && this.$refs.macroWell;
      if (well) {
        if (well.scrollTop) well.scrollTop = 0;
        if (well.scrollLeft) well.scrollLeft = 0;
      }
      if (
        typeof window !== "undefined" &&
        Number(window.innerWidth) >= 960 &&
        Number(window.innerHeight) >= 520 &&
        typeof document !== "undefined" &&
        typeof document.getElementById === "function"
      ) {
        const mainEl = document.getElementById("main-content");
        if (mainEl && mainEl.scrollTop) {
          mainEl.scrollTop = 0;
        }
      }
    },

    scrollActivePillIntoView() {
      const track = this.$refs && this.$refs.selectionPillsTrack;
      if (!track || typeof track.querySelector !== "function") return;
      const selector = this.fullImageSelected
        ? ".visual-selection-pill-full"
        : `[data-pill-index="${this.currentIndex}"]`;
      const pill = track.querySelector(selector);
      if (!pill) return;
      const pad = 6;
      if (
        typeof pill.getBoundingClientRect === "function" &&
        typeof track.getBoundingClientRect === "function"
      ) {
        const trackRect = track.getBoundingClientRect();
        const pillRect = pill.getBoundingClientRect();
        if (trackRect && pillRect && trackRect.width > 0) {
          if (pillRect.left < trackRect.left) {
            track.scrollLeft = Math.max(0, (Number(track.scrollLeft) || 0) + (pillRect.left - trackRect.left) - pad);
          } else if (pillRect.right > trackRect.right) {
            track.scrollLeft = Math.max(0, (Number(track.scrollLeft) || 0) + (pillRect.right - trackRect.right) + pad);
          }
          return;
        }
      }
      const trackWidth = Number(track.clientWidth) || 0;
      if (trackWidth <= 0) return;
      const pillLeft = Number(pill.offsetLeft) || 0;
      const pillRight = pillLeft + (Number(pill.offsetWidth) || 0);
      const curScroll = Number(track.scrollLeft) || 0;
      if (pillLeft < curScroll) {
        track.scrollLeft = Math.max(0, pillLeft - pad);
      } else if (pillRight > curScroll + trackWidth) {
        track.scrollLeft = Math.max(0, pillRight - trackWidth + pad);
      }
    },

    selectBoxOnStage(itemIdx, localIdx) {
      const it = this.items[itemIdx];
      let cursorChanged = false;
      if (it && Array.isArray(it.boxes) && it.boxes.length > 0) {
        const clampedLocal = Math.max(0, Math.min(it.boxes.length - 1, Number(localIdx) || 0));
        cursorChanged = this.boxCursorByUid[it.uid] !== clampedLocal;
        this.boxCursorByUid = { ...this.boxCursorByUid, [it.uid]: clampedLocal };
      }
      if (cursorChanged) {
        this.resetLoupeViewportState();
      }
      this.selectItem(itemIdx);
    },

    openBoxInLoupe(itemIdx, localIdx = 0) {
      const total = this.totalItems;
      const clampedItem = Math.max(0, Math.min(total - 1, Number(itemIdx) || 0));
      const it = this.items[clampedItem];
      const changed = this.currentIndex !== clampedItem;
      this.fullImageSelected = false;
      this.currentIndex = clampedItem;
      this.activeGroup = clampedItem + 1;
      if (it && Array.isArray(it.boxes) && it.boxes.length > 0) {
        const clampedLocal = Math.max(0, Math.min(it.boxes.length - 1, Number(localIdx) || 0));
        this.boxCursorByUid = { ...this.boxCursorByUid, [it.uid]: clampedLocal };
      }
      if (changed) {
        this.macroRotation = 0;
      }
      this.resetLoupeViewportState();
      this.setStageViewMode("loupe");
    },

    resetLoupeViewportState(animate = false) {
      if (animate) {
        this.triggerLoupeTransition();
      } else {
        this.loupeAnimating = false;
      }
      this.loupeZoomFactor = 1;
      this.loupePanX = 0;
      this.loupePanY = 0;
    },

    triggerLoupeTransition() {
      this.loupeAnimating = true;
      if (this.loupeAnimTimer) clearTimeout(this.loupeAnimTimer);
      this.loupeAnimTimer = setTimeout(() => {
        this.loupeAnimating = false;
      }, 240);
    },

    minLoupeZoomFactor() {
      const fitS = Math.max(0.0001, Number(this.loupeBaseFitScale) || 1);
      const cropS = Math.max(fitS, Number(this.loupeCropFitScale) || fitS);
      return Math.min(1, fitS / cropS);
    },

    maxLoupeZoomFactor() {
      return 6;
    },

    stageZoomScaleVal() {
      if (this.stageViewMode === "loupe") {
        const fitS = Math.max(0.0001, Number(this.loupeBaseFitScale) || 1);
        const cropS = Math.max(fitS, Number(this.loupeCropFitScale) || fitS);
        const factor = Math.max(0.1, Number(this.loupeZoomFactor) || 1);
        return Math.max(1, (cropS * factor) / fitS);
      }
      return Math.max(1, Number(this.stageViewport && this.stageViewport.zoomScale) || 1);
    },

    stageZoomLabel() {
      return `${Math.round(this.stageZoomScaleVal() * 100)}%`;
    },

    canZoomOutStage() {
      if (this.stageViewMode === "loupe") {
        return (Number(this.loupeZoomFactor) || 1) > this.minLoupeZoomFactor() + 0.01;
      }
      return this.stageZoomScaleVal() > 1.01;
    },

    canZoomInStage() {
      if (this.stageViewMode === "loupe") {
        return (Number(this.loupeZoomFactor) || 1) < this.maxLoupeZoomFactor() - 0.02;
      }
      return this.stageZoomScaleVal() < 7.95;
    },

    canResetStageZoom() {
      if (this.stageViewMode === "loupe") {
        return (
          Math.abs((Number(this.loupeZoomFactor) || 1) - 1) > 0.01 ||
          Math.abs(Number(this.loupePanX) || 0) > 0.5 ||
          Math.abs(Number(this.loupePanY) || 0) > 0.5
        );
      }
      const vp = this.stageViewport || {};
      return (
        (Number(vp.zoomScale) || 1) > 1.01 ||
        Math.abs(Number(vp.panRatioX) || 0) > 0.001 ||
        Math.abs(Number(vp.panRatioY) || 0) > 0.001
      );
    },

    stepStageZoom(direction) {
      const dir = Number(direction) >= 0 ? 1 : -1;
      if (this.stageViewMode === "loupe") {
        this.stepLoupeZoom(dir);
        return;
      }
      window.dispatchEvent(
        new CustomEvent("beaker-stage-step-zoom", {
          detail: { direction: dir },
        })
      );
    },

    resetStageZoom() {
      if (this.stageViewMode === "loupe") {
        this.resetLoupeViewportState(true);
        return;
      }
      window.dispatchEvent(new CustomEvent("beaker-stage-reset-zoom"));
    },

    selectFullImageOverview() {
      this.fullImageSelected = true;
      this.drawBoxMode = false;
      if (this.stageViewMode !== "overview") {
        this.stageViewMode = "overview";
      }
      this.resetStageZoom();
      window.dispatchEvent(new CustomEvent("beaker-stage-box-reset", { detail: {} }));
      this.$nextTick(() => {
        this.lockInspectorViewportScroll();
        this.scrollActivePillIntoView();
        this.renderHeaderCrop();
      });
    },

    activeConfidencePct() {
      const it = this.items[this.currentIndex];
      const raw =
        it && typeof it.confidence === "number" && !Number.isNaN(it.confidence)
          ? it.confidence
          : this.defaultConfidence;
      return Math.round(Math.max(0, Math.min(1, raw)) * 100);
    },

    fullImageDimensionsLabel() {
      const iw = Number(this.imageNaturalWidth) || 0;
      const ih = Number(this.imageNaturalHeight) || 0;
      return iw > 0 && ih > 0 ? `${iw}×${ih} px` : "";
    },

    activeCropDimensionsLabel() {
      const iw = Number(this.imageNaturalWidth) || 0;
      const ih = Number(this.imageNaturalHeight) || 0;
      if (this.fullImageSelected || this.itemBoxCount(this.currentIndex) === 0) {
        return iw > 0 && ih > 0 ? `${iw}×${ih} px` : "";
      }
      const box = this.currentMacroBox();
      if (!box) {
        return iw > 0 && ih > 0 ? `${iw}×${ih} px` : "";
      }
      const bw = Math.max(0.01, (Number(box.xmax) || 1) - (Number(box.xmin) || 0));
      const bh = Math.max(0.01, (Number(box.ymax) || 1) - (Number(box.ymin) || 0));
      if (iw > 0 && ih > 0) {
        return `${Math.max(1, Math.round(bw * iw))}×${Math.max(1, Math.round(bh * ih))} px`;
      }
      return `${Math.round(bw * 100)}×${Math.round(bh * 100)}%`;
    },

    visibleItemIndices() {
      const out = [];
      const total = this.totalItems;
      for (let i = 0; i < total; i++) {
        if (!this.items[i] || !this.items[i].mergedIntoUid) {
          out.push(i);
        }
      }
      return out.length ? out : [0];
    },

    prevItem() {
      const vis = this.visibleItemIndices();
      if (!vis.length) return;
      if (this.fullImageSelected) {
        this.selectItem(vis[vis.length - 1]);
        return;
      }
      if (vis.length <= 1) return;
      const pos = vis.indexOf(this.currentIndex);
      const nextPos = pos >= 0 ? (pos - 1 + vis.length) % vis.length : vis.length - 1;
      this.selectItem(vis[nextPos]);
    },

    nextItem() {
      const vis = this.visibleItemIndices();
      if (!vis.length) return;
      if (this.fullImageSelected) {
        this.selectItem(vis[0]);
        return;
      }
      if (vis.length <= 1) return;
      const pos = vis.indexOf(this.currentIndex);
      const nextPos = pos >= 0 ? (pos + 1) % vis.length : 0;
      this.selectItem(vis[nextPos]);
    },

    stepCounterLabel() {
      const vis = this.visibleItemIndices();
      const pos = Math.max(0, vis.indexOf(this.currentIndex));
      return window.beakerT("capture.inspector_part_of", {
        current: pos + 1,
        total: vis.length,
      });
    },

    saveSelectedLabel() {
      const count = this.selectedBatchCount;
      if (this.saveAsCollection) {
        return window.beakerT("capture.save_collection_btn", { count });
      }
      if (count === 1) {
        return window.beakerT("capture.save_one_part_btn");
      }
      return window.beakerT("capture.save_n_parts_btn", { count });
    },

    fpIdFor(idx) {
      if (this.items[idx] && typeof this.items[idx].footprint === "string") {
        return this.items[idx].footprint;
      }
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.id === "string") return entry.id;
      return idx === 0 ? this.footprintValue : "";
    },

    fpImgFor(idx) {
      if (this.items[idx] && typeof this.items[idx].imageUrl === "string") {
        return this.items[idx].imageUrl;
      }
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.imageUrl === "string") return entry.imageUrl;
      return idx === 0 ? this.previewImageUrl : "";
    },

    fpLibFor(idx) {
      if (this.items[idx] && typeof this.items[idx].library === "string") {
        return this.items[idx].library;
      }
      const entry = this.itemFootprints[idx];
      if (entry && typeof entry.library === "string") return entry.library;
      return idx === 0 ? this.previewLibrary : "";
    },

    normalizeInspectorBox(b, fallbackId) {
      const clamped = window.beakerClampNormalizedBox(
        {
          x: Number(b && b.x) || 0,
          y: Number(b && b.y) || 0,
          w: Number(b && b.w) || 0.1,
          h: Number(b && b.h) || 0.1,
        },
        window.BEAKER_BBOX_MIN_SIZE
      );
      const rawOrig =
        b && b.original_bbox && typeof b.original_bbox === "object" ? b.original_bbox : clamped;
      const orig = window.beakerClampNormalizedBox(
        {
          x: rawOrig.x !== undefined ? Number(rawOrig.x) : clamped.x,
          y: rawOrig.y !== undefined ? Number(rawOrig.y) : clamped.y,
          w: rawOrig.w !== undefined ? Number(rawOrig.w) : clamped.w,
          h: rawOrig.h !== undefined ? Number(rawOrig.h) : clamped.h,
        },
        window.BEAKER_BBOX_MIN_SIZE
      );
      return {
        id: (b && b.id) || fallbackId,
        x: clamped.x,
        y: clamped.y,
        w: clamped.w,
        h: clamped.h,
        original_bbox: { ...orig },
        label: (b && b.label) || "",
        ocr: (b && b.ocr) || "",
        color_bands_locked: Boolean(b && b.color_bands_locked),
      };
    },

    activeBoxObjectFor(idx = this.currentIndex) {
      const it = this.items[idx];
      if (!it || !Array.isArray(it.boxes) || !it.boxes.length) return null;
      return it.boxes[this.activeBoxIndexFor(idx)] || it.boxes[0] || null;
    },

    hasBoxDivergedFromOriginal(idx = this.currentIndex) {
      const b = this.activeBoxObjectFor(idx);
      if (!b || !b.original_bbox) return false;
      const orig = b.original_bbox;
      const eps = 0.0002;
      return (
        Math.abs((Number(b.x) || 0) - (Number(orig.x) || 0)) > eps ||
        Math.abs((Number(b.y) || 0) - (Number(orig.y) || 0)) > eps ||
        Math.abs((Number(b.w) || 0) - (Number(orig.w) || 0)) > eps ||
        Math.abs((Number(b.h) || 0) - (Number(orig.h) || 0)) > eps
      );
    },

    isActiveBoxModified(idx = this.currentIndex) {
      if (this.boxTransformInFlight && !this.boxModifiedBeforeDrag) {
        return false;
      }
      return this.hasBoxDivergedFromOriginal(idx);
    },

    beginInspectorBoxTransform(itemIdx = this.currentIndex) {
      this.pushBoxUndoSnapshot();
      this.boxModifiedBeforeDrag = this.hasBoxDivergedFromOriginal(itemIdx);
      this.boxTransformInFlight = true;
    },

    endInspectorBoxTransform() {
      this.boxTransformInFlight = false;
      this.boxModifiedBeforeDrag = false;
    },

    updateInspectorBoxRect(itemIdx, localIdx, nextRect, persist = false) {
      const it = this.items[itemIdx];
      if (!it || !Array.isArray(it.boxes) || !it.boxes[localIdx]) return;
      const clamped = window.beakerClampNormalizedBox(nextRect, window.BEAKER_BBOX_MIN_SIZE);
      const targetBox = it.boxes[localIdx];
      if (!targetBox.original_bbox) {
        targetBox.original_bbox = {
          x: targetBox.x,
          y: targetBox.y,
          w: targetBox.w,
          h: targetBox.h,
        };
      }
      targetBox.x = clamped.x;
      targetBox.y = clamped.y;
      targetBox.w = clamped.w;
      targetBox.h = clamped.h;
      this.renderMacroCrop();
      if (persist) {
        this.scheduleSaveState(true);
      }
    },

    commitInspectorBoxTransform(itemIdx, localIdx) {
      this.endInspectorBoxTransform();
      this.renderMacroCrop();
      if (
        typeof itemIdx === "number" &&
        this.macroImageLoaded &&
        this.isResistorItem(itemIdx) &&
        !this.isColorBandsLocked(itemIdx, localIdx)
      ) {
        this.scanResistorItemCrop(itemIdx, {
          applyToFields: true,
          renderPreview: itemIdx === this.currentIndex && this.resistorScanPreviewVisible,
          singleActiveBox: true,
        });
      }
      this.scheduleSaveState(true);
    },

    resetActiveBox(idx = this.currentIndex) {
      this.endInspectorBoxTransform();
      const it = this.items[idx];
      if (!it || !Array.isArray(it.boxes) || !it.boxes.length) return;
      const bIdx = this.activeBoxIndexFor(idx);
      const b = it.boxes[bIdx];
      if (!b || !b.original_bbox) return;
      const orig = window.beakerClampNormalizedBox(b.original_bbox, window.BEAKER_BBOX_MIN_SIZE);
      b.x = orig.x;
      b.y = orig.y;
      b.w = orig.w;
      b.h = orig.h;
      this.$nextTick(() => this.renderMacroCrop());
      window.dispatchEvent(
        new CustomEvent("beaker-stage-box-reset", {
          detail: { itemIdx: idx, localIdx: bIdx, box: { ...orig } },
        })
      );
      this.scheduleSaveState(true);
    },

    markQuantityManual(idx) {
      const it = this.items[idx];
      if (!it) return;
      it.quantityManualOverride = true;
      this.scheduleSaveState(false);
    },

    stepItemQuantity(idx, delta) {
      const it = this.items[idx];
      if (!it) return;
      const cur = Number(it.quantity);
      const base = Number.isFinite(cur) ? cur : 1;
      const next = Math.max(0, Math.round((base + delta) * 1000) / 1000);
      it.quantity = next;
      this.markQuantityManual(idx);
    },

    setMobileInspectorTab(tab) {
      const nextTab = tab === "image" ? "image" : "details";
      this.mobileInspectorTab = nextTab;
      this.$nextTick(() => {
        this.onStageWindowResize();
        this.renderHeaderCrop();
        if (this.stageViewMode === "loupe") {
          this.renderMacroCrop();
        }
      });
    },

    onHeaderCropClick() {
      const isMobile =
        typeof window !== "undefined" &&
        window.matchMedia &&
        window.matchMedia("(max-width: 767px)").matches;
      if (isMobile) {
        if (this.fullImageSelected) {
          this.setStageViewMode("overview");
        }
        this.setMobileInspectorTab("image");
        return;
      }
      if (this.fullImageSelected) {
        this.setStageViewMode("overview");
      } else {
        this.toggleStageViewMode();
      }
    },

    mobileCanStepPartOrBox() {
      const vis = this.visibleItemIndices();
      if (this.fullImageSelected) return vis.length >= 1;
      if (vis.length > 1) return true;
      return this.itemBoxCount(this.currentIndex) > 1;
    },

    mobilePartOrBoxLabel() {
      const vis = this.visibleItemIndices();
      if (vis.length > 1 || this.fullImageSelected) {
        const pos = Math.max(0, vis.indexOf(this.currentIndex));
        return `${pos + 1}/${vis.length}`;
      }
      const bCount = this.itemBoxCount(this.currentIndex);
      if (bCount > 1) {
        return this.activeBoxIndexLabel(this.currentIndex);
      }
      return "1/1";
    },

    mobilePrevPartOrBox() {
      const vis = this.visibleItemIndices();
      if (vis.length > 1 || this.fullImageSelected) {
        this.prevItem();
        return;
      }
      if (this.itemBoxCount(this.currentIndex) > 1) {
        this.stepMacroBox(-1);
      }
    },

    mobileNextPartOrBox() {
      const vis = this.visibleItemIndices();
      if (vis.length > 1 || this.fullImageSelected) {
        this.nextItem();
        return;
      }
      if (this.itemBoxCount(this.currentIndex) > 1) {
        this.stepMacroBox(1);
      }
    },

    totalBoxCount() {
      return this.items.reduce(
        (sum, it) => sum + (it && Array.isArray(it.boxes) ? it.boxes.length : 0),
        0
      );
    },

    canUndoClearBoxes() {
      return Boolean(this.clearedBoxesUndoSnapshot);
    },

    clearAllBoxes() {
      if (this.totalBoxCount() === 0) return;
      this.endInspectorBoxTransform();
      this.clearedBoxesUndoSnapshot = this.serializeInspectorState();

      const anchorIdx =
        this.currentIndex >= 0 && this.currentIndex < this.initialServerCount
          ? this.currentIndex
          : 0;
      if (this.items.length > this.initialServerCount) {
        this.items.splice(this.initialServerCount);
      }

      const anchor = this.items[anchorIdx] || this.items[0];
      if (!anchor) return;
      const realAnchorIdx = this.items.indexOf(anchor);
      const prevBoxCount = Array.isArray(anchor.boxes) ? anchor.boxes.length : 0;

      anchor.included = true;
      anchor.mergedIntoUid = "";
      if (
        !anchor.quantityManualOverride &&
        prevBoxCount > 1 &&
        Number(anchor.quantity) === prevBoxCount
      ) {
        anchor.quantity = 1;
      }
      anchor.boxes = [];

      const nextExcluded = {};
      this.items.forEach((it, idx) => {
        if (!it || idx === realAnchorIdx) return;
        it.included = false;
        it.mergedIntoUid = anchor.uid;
        it.boxes = [];
        nextExcluded[idx] = true;
      });
      this.excludedMap = nextExcluded;
      this.boxCursorByUid = { ...this.boxCursorByUid, [anchor.uid]: 0 };
      this.batchTotal = this.items.length;
      this.drawBoxMode = false;
      if (this.stageViewMode === "loupe") {
        this.stageViewMode = "overview";
      }
      this.selectItem(realAnchorIdx);
      window.dispatchEvent(new CustomEvent("beaker-stage-box-reset", { detail: {} }));
      this.scheduleSaveState(true);
    },

    undoClearBoxes() {
      if (!this.clearedBoxesUndoSnapshot) return;
      const snap = this.clearedBoxesUndoSnapshot;
      this.clearedBoxesUndoSnapshot = null;
      this.endInspectorBoxTransform();
      this.applySavedSnapshot(snap);
      this.$nextTick(() => this.renderMacroCrop());
      window.dispatchEvent(new CustomEvent("beaker-stage-box-reset", { detail: {} }));
      this.scheduleSaveState(true);
    },

    itemBoxCount(idx) {
      const it = this.items[idx];
      return it && Array.isArray(it.boxes) ? it.boxes.length : 0;
    },

    hasActiveBox(idx = this.currentIndex) {
      return Boolean(!this.drawBoxMode && this.isIncluded(idx) && this.itemBoxCount(idx) > 0);
    },

    activeBoxIndexFor(idx) {
      const it = this.items[idx];
      if (!it || !Array.isArray(it.boxes) || !it.boxes.length) return 0;
      const raw = Number(this.boxCursorByUid[it.uid] || 0);
      return ((raw % it.boxes.length) + it.boxes.length) % it.boxes.length;
    },

    activeBoxIndexLabel(idx) {
      const cnt = Math.max(1, this.itemBoxCount(idx));
      return `${this.activeBoxIndexFor(idx) + 1}/${cnt}`;
    },

    itemBboxJson(idx) {
      const it = this.items[idx];
      if (!it || !Array.isArray(it.boxes) || !it.boxes.length) return "";
      const b = it.boxes[this.activeBoxIndexFor(idx)] || it.boxes[0];
      const round4 = (v) => Math.round((Number(v) || 0) * 10000) / 10000;
      return JSON.stringify([round4(b.y), round4(b.x), round4(b.y + b.h), round4(b.x + b.w)]);
    },

    allFlatBoxes() {
      const out = [];
      let flatIdx = 0;
      this.items.forEach((it, itemIdx) => {
        const list = Array.isArray(it.boxes) ? it.boxes : [];
        list.forEach((b, localIdx) => {
          const x = Math.max(0, Math.min(1, Number(b.x) || 0));
          const y = Math.max(0, Math.min(1, Number(b.y) || 0));
          const w = Math.max(0.015, Math.min(1 - x, Number(b.w) || 0.1));
          const h = Math.max(0.015, Math.min(1 - y, Number(b.h) || 0.1));
          const svgX = Math.round(x * 10000) / 10;
          const svgY = Math.round(y * 10000) / 10;
          const svgW = Math.round(w * 10000) / 10;
          const svgH = Math.round(h * 10000) / 10;
          out.push({
            id: b.id || `box-${itemIdx}-${localIdx}`,
            flatIdx: flatIdx++,
            itemIdx,
            localIdx,
            x,
            y,
            w,
            h,
            svgX,
            svgY,
            svgW,
            svgH,
            tagY: svgY >= 36 ? svgY : svgY + 4,
          });
        });
      });
      return out;
    },

    setStageViewMode(mode) {
      const next = mode === "loupe" ? "loupe" : "overview";
      const enteringLoupe = next === "loupe" && this.stageViewMode !== "loupe";
      this.stageViewMode = next;
      if (next === "loupe") {
        this.drawBoxMode = false;
        if (this.fullImageSelected && this.totalItems > 0) {
          this.fullImageSelected = false;
        }
        if (enteringLoupe) {
          this.resetLoupeViewportState(false);
        }
        this.$nextTick(() => this.renderMacroCrop());
      } else {
        this.$nextTick(() => {
          const vp = this.stageViewport;
          if (
            vp &&
            (vp.zoomScale > 1.005 ||
              Math.abs(Number(vp.panRatioX) || 0) > 0.001 ||
              Math.abs(Number(vp.panRatioY) || 0) > 0.001)
          ) {
            window.dispatchEvent(
              new CustomEvent("beaker-stage-restore-viewport", {
                detail: vp,
              })
            );
          }
        });
      }
      this.scheduleSaveState(false);
    },

    toggleStageViewMode() {
      this.setStageViewMode(this.stageViewMode === "loupe" ? "overview" : "loupe");
    },

    toggleDrawBoxMode() {
      if (this.stageViewMode !== "overview") {
        this.stageViewMode = "overview";
      }
      this.drawBoxMode = !this.drawBoxMode;
      this.scheduleSaveState(false);
    },

    commitDrawnBox(rect) {
      this.pushBoxUndoSnapshot();
      const curIdx = this.currentIndex;
      const curItem = this.items[curIdx] || null;
      const refItem = curItem || this.items[0] || null;
      const clampedRect = window.beakerClampNormalizedBox(rect, window.BEAKER_BBOX_MIN_SIZE);

      // If the active included item has no bounding boxes yet (e.g. after Clear Boxes or offline scan),
      // attach the newly drawn reference box directly to it without resetting any manual Quantity override.
      if (
        curItem &&
        this.isIncluded(curIdx) &&
        !curItem.mergedIntoUid &&
        (!Array.isArray(curItem.boxes) || curItem.boxes.length === 0)
      ) {
        const attachBox = {
          id: `box-${curItem.uid || "item-" + curIdx}-${++this.uidSeq}`,
          x: clampedRect.x,
          y: clampedRect.y,
          w: clampedRect.w,
          h: clampedRect.h,
          original_bbox: { ...clampedRect },
          label: curItem.name || "",
          ocr: curItem.ocrText || "",
          color_bands_locked: false,
        };
        curItem.boxes = [attachBox];
        curItem.isManualBox = true;
        this.boxCursorByUid = { ...this.boxCursorByUid, [curItem.uid]: 0 };
        this.drawBoxMode = false;
        this.selectItem(curIdx);
        if (this.macroImageLoaded && this.isResistorItem(curIdx)) {
          this.setColorBandsLocked(curIdx, false);
          this.scanResistorItemCrop(curIdx, {
            applyToFields: true,
            renderPreview: false,
            singleActiveBox: true,
          });
        }
        this.$nextTick(() => this.renderMacroCrop());
        this.scheduleSaveState(true);
        return;
      }

      const nextNum = this.items.length + 1;
      const uid = `manual-${Date.now()}-${++this.uidSeq}`;
      const newBox = {
        id: `box-${uid}`,
        x: clampedRect.x,
        y: clampedRect.y,
        w: clampedRect.w,
        h: clampedRect.h,
        original_bbox: { ...clampedRect },
        label: "",
        ocr: "",
        color_bands_locked: false,
      };

      const curDom = this.activeDomain || (refItem ? this.effectivePluginType(this.currentIndex) : "electronics");
      const newItem = {
        uid,
        included: true,
        isManualBox: true,
        isSplitChild: false,
        analyzingCrop: false,
        cropError: "",
        cropTelemetry: "",
        pluginType: curDom,
        fillLevel: "FULL",
        thread: refItem ? refItem.thread || "" : "",
        length: "",
        standard: refItem ? refItem.standard || "" : "",
        material: refItem ? refItem.material || "" : "",
        headType: refItem ? refItem.headType || "" : "",
        drive: refItem ? refItem.drive || "" : "",
        categorySlug: curDom === "fasteners" ? "fasteners.screws_bolts" : "",
        suggestedCategoryEn: "",
        suggestedCategoryDe: "",
        name: window.beakerT("capture.manual_part_default_name", { num: nextNum }),
        mpn: "",
        quantity: 1,
        quantityManualOverride: false,
        categoryPath: refItem
          ? refItem.categoryPath || this.defaultCategoryRootForDomain(curDom)
          : this.defaultCategoryRootForDomain(curDom),
        isNewCategory: false,
        approveNewCategory: true,
        storageLocationId:
          this.preselectedLocationId || (refItem ? refItem.storageLocationId || "" : ""),
        footprint: "",
        imageUrl: "",
        library: "",
        description: "",
        value: "",
        package: "",
        manufacturer: "",
        voltage: "",
        minQuantity: curDom === "fasteners" ? 0 : 2,
        unit: refItem ? refItem.unit || "pcs" : "pcs",
        datasheetUrl: "",
        componentClass: refItem && this.isResistorItem(this.currentIndex) ? "resistor" : "",
        color_bands_locked: false,
        resistorAnalyzer: null,
        ocrText: "",
        detected_ocr: "",
        boxes: [newBox],
      };
      newItem.resistorAnalyzer = this.buildInitialResistorAnalyzer(newItem);

      this.items.push(newItem);
      const newIdx = this.items.length - 1;
      this.batchTotal = this.items.length;
      this.drawBoxMode = false;
      this.selectItem(newIdx);
      if (this.macroImageLoaded && this.isResistorItem(newIdx)) {
        this.scanResistorItemCrop(newIdx, {
          applyToFields: true,
          renderPreview: false,
          singleActiveBox: true,
        });
      }
      this.scheduleSaveState(true);
    },

    splitActiveBox() {
      const idx = this.currentIndex;
      const src = this.items[idx];
      if (!src || !Array.isArray(src.boxes) || src.boxes.length <= 1) return;
      this.pushBoxUndoSnapshot();

      const bIdx = this.activeBoxIndexFor(idx);
      const detached = src.boxes[bIdx];
      const remaining = src.boxes.filter((_, i) => i !== bIdx);
      src.boxes = remaining;
      src.quantity = Math.max(1, (Number(src.quantity) || remaining.length + 1) - 1);
      this.boxCursorByUid = {
        ...this.boxCursorByUid,
        [src.uid]: Math.min(bIdx, Math.max(0, remaining.length - 1)),
      };

      const splitLocked = this.isColorBandsLocked(idx, bIdx);
      const uid = `split-${Date.now()}-${++this.uidSeq}`;
      const splitRa = src.resistorAnalyzer
        ? {
            ...src.resistorAnalyzer,
            bands: [...(src.resistorAnalyzer.bands || [])],
            scannedOnce: splitLocked,
            color_bands_locked: splitLocked,
          }
        : null;
      const splitItem = {
        uid,
        included: true,
        isManualBox: false,
        isSplitChild: true,
        analyzingCrop: false,
        cropError: "",
        cropTelemetry: "",
        pluginType: src.pluginType || this.effectivePluginType(idx),
        fillLevel: src.fillLevel || "FULL",
        thread: src.thread || "",
        length: src.length || "",
        standard: src.standard || "",
        material: src.material || "",
        headType: src.headType || "",
        drive: src.drive || "",
        categorySlug: src.categorySlug || "",
        suggestedCategoryEn: src.suggestedCategoryEn || "",
        suggestedCategoryDe: src.suggestedCategoryDe || "",
        name: src.name || window.beakerT("capture.manual_part_default_name", { num: idx + 2 }),
        mpn: src.mpn || "",
        quantity: 1,
        quantityManualOverride: false,
        categoryPath: src.categoryPath || "Electronics",
        isNewCategory: Boolean(src.isNewCategory),
        approveNewCategory: src.approveNewCategory !== false,
        storageLocationId: src.storageLocationId || this.preselectedLocationId || "",
        footprint: src.footprint || "",
        imageUrl: src.imageUrl || "",
        library: src.library || "",
        description: src.description || "",
        value: src.value || "",
        package: src.package || "",
        manufacturer: src.manufacturer || "",
        voltage: src.voltage || "",
        minQuantity: typeof src.minQuantity === "number" ? src.minQuantity : 2,
        unit: src.unit || "pcs",
        datasheetUrl: src.datasheetUrl || "",
        componentClass: src.componentClass || "",
        color_bands_locked: splitLocked,
        resistorAnalyzer: splitRa,
        ocrText: detached.ocr || "",
        detected_ocr: detached.ocr || "",
        boxes: [
          this.normalizeInspectorBox(
            {
              ...detached,
              id: `box-${uid}`,
              color_bands_locked: splitLocked,
            },
            `box-${uid}`
          ),
        ],
      };
      if (!splitItem.resistorAnalyzer) {
        splitItem.resistorAnalyzer = this.buildInitialResistorAnalyzer(splitItem);
      }

      this.items.splice(idx + 1, 0, splitItem);
      this.batchTotal = this.items.length;
      this.selectItem(idx + 1);
      this.scheduleSaveState(true);
    },

    deleteActiveBox() {
      const idx = this.currentIndex;
      const src = this.items[idx];
      if (!src || this.drawBoxMode || !this.isIncluded(idx)) return;
      this.pushBoxUndoSnapshot();
      this.endInspectorBoxTransform();

      const boxes = Array.isArray(src.boxes) ? src.boxes : [];
      if (boxes.length > 1) {
        const bIdx = this.activeBoxIndexFor(idx);
        this._lastDeletedBoxUndo = {
          itemUid: src.uid,
          boxIdx: bIdx,
          box: JSON.parse(JSON.stringify(boxes[bIdx])),
          quantity: src.quantity,
          quantityManualOverride: Boolean(src.quantityManualOverride),
        };
        const remaining = boxes.filter((_, i) => i !== bIdx);
        src.boxes = remaining;
        if (!src.quantityManualOverride) {
          src.quantity = remaining.length;
        }
        const nextBoxIdx = Math.min(bIdx, Math.max(0, remaining.length - 1));
        this.boxCursorByUid = {
          ...this.boxCursorByUid,
          [src.uid]: nextBoxIdx,
        };
        this.resetLoupeViewportState(false);
        this.$nextTick(() => this.renderMacroCrop());
        if (this.stageZoomScaleVal() > 1.05) {
          const focusBox = this.currentMacroBox();
          if (focusBox) {
            window.dispatchEvent(
              new CustomEvent("beaker-stage-focus-box", {
                detail: { box: focusBox, toggle: false },
              })
            );
          }
        }
        this.scheduleSaveState(true);
        return;
      }

      src.included = false;
      this.excludedMap = { ...this.excludedMap, [idx]: true };

      const vis = this.visibleItemIndices();
      const curPos = vis.indexOf(idx);
      let nextIdx = -1;
      if (vis.length > 1) {
        const startPos = curPos >= 0 ? curPos : 0;
        for (let step = 1; step < vis.length; step++) {
          const cand = vis[(startPos + step) % vis.length];
          if (this.isIncluded(cand)) {
            nextIdx = cand;
            break;
          }
        }
      }
      if (nextIdx >= 0) {
        this.selectItem(nextIdx);
      }
      this.scheduleSaveState(true);
    },

    pushBoxUndoSnapshot() {
      try {
        this._boxUndoSnapshot = {
          items: JSON.parse(JSON.stringify(this.items || [])),
          excludedMap: { ...(this.excludedMap || {}) },
          boxCursorByUid: { ...(this.boxCursorByUid || {}) },
          currentIndex: this.currentIndex,
          fullImageSelected: Boolean(this.fullImageSelected),
          batchTotal: this.batchTotal,
        };
      } catch (_e) {}
    },

    showUndoToast() {
      if (typeof window.showBeakerToast === "function") {
        const msg =
          (typeof window.beakerT === "function" && window.beakerT("shortcuts.action_undone")) ||
          "Action undone";
        window.showBeakerToast(msg, { testId: "beaker-undo-toast" });
      }
    },

    undoDeleteActiveBox() {
      const snap = this._boxUndoSnapshot;
      if (snap) {
        this.items = snap.items;
        this.excludedMap = { ...snap.excludedMap };
        this.boxCursorByUid = { ...snap.boxCursorByUid };
        this.batchTotal = snap.batchTotal || this.items.length;
        this.fullImageSelected = Boolean(snap.fullImageSelected);
        this._boxUndoSnapshot = null;
        this._lastDeletedBoxUndo = null;
        const safeIdx = Math.max(0, Math.min(Number(snap.currentIndex) || 0, Math.max(0, this.items.length - 1)));
        this.selectItem(safeIdx);
        this.$nextTick(() => this.renderMacroCrop());
        this.scheduleSaveState(true);
        this.showUndoToast();
        return true;
      }
      const u = this._lastDeletedBoxUndo;
      if (!u) return false;
      const itemIdx = this.items.findIndex((it) => it && it.uid === u.itemUid);
      if (itemIdx < 0) return false;
      const src = this.items[itemIdx];
      if (!Array.isArray(src.boxes)) src.boxes = [];
      const insertAt = Math.max(0, Math.min(u.boxIdx, src.boxes.length));
      src.boxes.splice(insertAt, 0, u.box);
      if (!src.quantityManualOverride) {
        src.quantity = src.boxes.length;
      }
      this.boxCursorByUid = {
        ...this.boxCursorByUid,
        [src.uid]: insertAt,
      };
      this._lastDeletedBoxUndo = null;
      this.fullImageSelected = false;
      this.selectItem(itemIdx);
      this.$nextTick(() => this.renderMacroCrop());
      this.scheduleSaveState(true);
      this.showUndoToast();
      return true;
    },

    canAnalyzeCrop(idx) {
      return Boolean(this.stagedImageUrl && this.itemBoxCount(idx) > 0);
    },

    async analyzeActiveCrop(idx) {
      const targetIdx = typeof idx === "number" ? idx : this.currentIndex;
      const it = this.items[targetIdx];
      if (!it || !this.stagedImageUrl || !Array.isArray(it.boxes) || !it.boxes.length) return;
      if (it.analyzingCrop) return;

      const b = it.boxes[this.activeBoxIndexFor(targetIdx)] || it.boxes[0];
      it.analyzingCrop = true;
      it.cropError = "";

      try {
        const resp = await fetch("/items/capture/analyze-crop", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            staged_image_url: this.stagedImageUrl,
            x: b.x,
            y: b.y,
            w: b.w,
            h: b.h,
            padding: 0.14,
            rotation_deg: this.macroRotation || 0,
            prompt_hint: "",
            plugin_type: this.effectivePluginType(targetIdx),
          }),
        });
        if (!resp.ok) {
          let msg = `HTTP ${resp.status}`;
          try {
            const errJson = await resp.json();
            if (errJson && errJson.detail) msg = String(errJson.detail);
          } catch (_e) {}
          it.cropError = msg;
          return;
        }
        const data = await resp.json();
        const tel = data.telemetry || {};
        if (tel.used_fallback) {
          it.cropError =
            tel.warning ||
            window.beakerT("capture.fallback_banner_title") ||
            window.beakerT("capture.fallback_notice");
          return;
        }
        const attrs = data.attributes || {};
        const fpRes = data.footprint_resolved || {};
        if (typeof data.confidence === "number") it.confidence = data.confidence;
        if (data.suggested_name) it.name = data.suggested_name;
        if (typeof data.description === "string") it.description = data.description;
        if (data.category_path_str) it.categoryPath = data.category_path_str;
        if (typeof data.category_slug === "string") it.categorySlug = data.category_slug;
        if (typeof data.suggested_category_en === "string") it.suggestedCategoryEn = data.suggested_category_en;
        if (typeof data.suggested_category_de === "string") it.suggestedCategoryDe = data.suggested_category_de;
        it.isNewCategory = Boolean(data.is_new_category);
        if (data.suggested_unit) it.unit = data.suggested_unit;
        if (typeof data.ocr_text === "string") {
          it.ocrText = data.ocr_text;
          it.detected_ocr = data.ocr_text;
          if (b) b.ocr = data.ocr_text;
        }
        if (typeof data.plugin_type === "string" && data.plugin_type) {
          it.pluginType = data.plugin_type;
          if (targetIdx === this.currentIndex) {
            this.activeDomain = data.plugin_type;
          }
        }
        if (typeof data.fill_level === "string" && data.fill_level) {
          it.fillLevel = data.fill_level.toUpperCase();
        }
        if (typeof attrs.thread === "string") it.thread = attrs.thread;
        if (typeof attrs.length === "string") it.length = attrs.length;
        if (typeof attrs.standard === "string") it.standard = attrs.standard;
        if (typeof attrs.material === "string") it.material = attrs.material;
        if (typeof attrs.head_type === "string") it.headType = attrs.head_type;
        if (typeof attrs.drive === "string") it.drive = attrs.drive;
        if (typeof attrs.mpn === "string") it.mpn = attrs.mpn;
        if (typeof attrs.package === "string") it.package = attrs.package;
        if (typeof attrs.value === "string") it.value = attrs.value;
        if (typeof attrs.manufacturer === "string") it.manufacturer = attrs.manufacturer;
        if (typeof attrs.voltage === "string") it.voltage = attrs.voltage;
        if (typeof attrs.datasheet_url === "string") it.datasheetUrl = attrs.datasheet_url;
        if (typeof attrs.component_class === "string") it.componentClass = attrs.component_class;
        it.resistorAnalyzer = this.buildInitialResistorAnalyzer(it);
        if (this.macroImageLoaded && this.isResistorItem(targetIdx)) {
          this.scanResistorItemCrop(targetIdx, {
            applyToFields: true,
            renderPreview: targetIdx === this.currentIndex,
          });
        }

        const fpId = fpRes.id || attrs.footprint || "";
        if (fpId) {
          it.footprint = fpId;
          it.imageUrl = fpRes.image_url || "";
          it.library = fpRes.library || "";
          this.itemFootprints = {
            ...this.itemFootprints,
            [targetIdx]: { id: fpId, imageUrl: it.imageUrl, library: it.library },
          };
        }
        if (tel.total_tokens) {
          it.cropTelemetry = `${tel.total_tokens} tok · ${tel.latency_ms || 0} ms`;
        } else {
          it.cropTelemetry = `${tel.provider_used || "AI"}`;
        }
      } catch (err) {
        it.cropError = String(err && err.message ? err.message : err);
      } finally {
        it.analyzingCrop = false;
        this.scheduleSaveState(true);
      }
    },

    init() {
      this.jobId = (this.$el.dataset.jobId || "").trim();
      this.userId = (this.$el.dataset.userId || "1").trim() || "1";
      this.stagedImageUrl = (this.$el.dataset.stagedImage || "").trim();
      this.imageNaturalWidth = Math.max(0, Number(this.$el.dataset.imageWidth) || 0);
      this.imageNaturalHeight = Math.max(0, Number(this.$el.dataset.imageHeight) || 0);
      const rawConf = Number(this.$el.dataset.defaultConfidence);
      if (!Number.isNaN(rawConf) && rawConf >= 0) {
        this.defaultConfidence = rawConf;
      }
      const initDom = (this.$el.dataset.captureDomain || "electronics").trim().toLowerCase();
      this.activeDomain = initDom || "electronics";
      this.preselectedLocationId = (this.$el.dataset.preselectedLocation || "").trim();
      this.collectionParentLocationId = this.preselectedLocationId;
      this.aiPromptHint = (this.$el.dataset.promptText || "").trim();
      this.aiNoteOpen = Boolean(this.aiPromptHint);
      this.reanalyzeProvider = (this.$el.dataset.llmProvider || "openai_compatible").trim() || "openai_compatible";
      this.reanalyzeModel = (this.$el.dataset.llmModel || "").trim();
      try {
        const rawModels = this.$el.dataset.llmModels;
        if (rawModels) {
          const parsedModels = JSON.parse(rawModels);
          if (Array.isArray(parsedModels) && parsedModels.length > 0) {
            this.reanalyzeModels = parsedModels;
          }
        }
      } catch (_mErr) {}
      if (!this.reanalyzeModels.length && this.reanalyzeModel) {
        this.reanalyzeModels = [this.reanalyzeModel];
      }
      if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
        window.addEventListener("beaker:forbidden", () => {
          this.isSubmitting = false;
          this.reanalyzeModelsLoading = false;
        });
      }
      try {
        const rawDomainCats = this.$el.dataset.domainCategories;
        if (rawDomainCats) {
          const parsedDomainCats = JSON.parse(rawDomainCats);
          if (parsedDomainCats && typeof parsedDomainCats === "object" && !Array.isArray(parsedDomainCats)) {
            this.domainCategories = parsedDomainCats;
          }
        }
      } catch (_dcErr) {
        this.domainCategories = {};
      }
      try {
        const rawCats = this.$el.dataset.existingCategories;
        if (rawCats) {
          const parsedCats = JSON.parse(rawCats);
          if (Array.isArray(parsedCats)) {
            this.existingCategories = parsedCats
              .map((c) => String(c || "").trim())
              .filter(Boolean);
          }
        }
      } catch (_cErr) {
        this.existingCategories = [];
      }
      try {
        const rawDet = this.$el.dataset.detections;
        if (rawDet) {
          const parsedDet = JSON.parse(rawDet);
          if (Array.isArray(parsedDet)) {
            this.detections = parsedDet;
          }
        }
      } catch (_err) {
        this.detections = [];
      }

      try {
        const raw = this.$el.dataset.inspectorItems;
        if (raw) {
          const parsed = JSON.parse(raw);
          if (Array.isArray(parsed)) {
            const map = {};
            const meta = {};
            this.items = parsed.map((it, idx) => {
              const rawBoxes = Array.isArray(it.boxes) ? it.boxes : [];
              const normBoxes = rawBoxes.map((b, bIdx) =>
                this.normalizeInspectorBox(b, `box-init-${idx}-${bIdx}`)
              );
              map[idx] = {
                id: it.footprint || "",
                imageUrl: it.imageUrl || "",
                library: it.library || "",
              };
              meta[idx] = {
                ocrText: it.ocrText || "",
                bbox: normBoxes.length
                  ? [
                      normBoxes[0].y,
                      normBoxes[0].x,
                      normBoxes[0].y + normBoxes[0].h,
                      normBoxes[0].x + normBoxes[0].w,
                    ]
                  : null,
              };
              const parsedQty = Number(it.quantity);
              const baseQty = Number.isFinite(parsedQty) && parsedQty >= 0 ? parsedQty : 1;
              const defaultQty =
                normBoxes.length > 1 ? Math.max(normBoxes.length, baseQty) : baseQty;
              const itemPlugin =
                it.pluginType ||
                this.inferPluginTypeFromCategory(it.categoryPath, it.categorySlug) ||
                this.activeDomain ||
                "electronics";
              return {
                uid: it.uid || `item-${idx}`,
                included: it.included !== false,
                isManualBox: Boolean(it.isManualBox),
                isSplitChild: Boolean(it.isSplitChild),
                analyzingCrop: false,
                cropError: "",
                cropTelemetry: "",
                accordionOpen: false,
                pluginType: itemPlugin,
                fillLevel: it.fillLevel || "FULL",
                thread: it.thread || "",
                length: it.length || "",
                standard: it.standard || "",
                material: it.material || "",
                headType: it.headType || "",
                drive: it.drive || "",
                categorySlug: it.categorySlug || "",
                suggestedCategoryEn: it.suggestedCategoryEn || "",
                suggestedCategoryDe: it.suggestedCategoryDe || "",
                name: it.name || "",
                mpn: it.mpn || "",
                quantity: defaultQty,
                quantityManualOverride: Boolean(it.quantityManualOverride),
                categoryPath: it.categoryPath || "Electronics",
                isNewCategory: Boolean(it.isNewCategory),
                approveNewCategory: it.approveNewCategory !== false,
                storageLocationId:
                  it.storageLocationId !== undefined
                    ? String(it.storageLocationId)
                    : this.preselectedLocationId,
                footprint: it.footprint || "",
                imageUrl: it.imageUrl || "",
                library: it.library || "",
                description: it.description || "",
                value: it.value || "",
                package: it.package || "",
                manufacturer: it.manufacturer || "",
                voltage: it.voltage || "",
                customAttrs: (it.customAttrs && typeof it.customAttrs === "object") ? { ...it.customAttrs } : {},
                minQuantity:
                  typeof it.minQuantity === "number"
                    ? it.minQuantity
                    : itemPlugin === "fasteners"
                      ? 0
                      : 2,
                unit: it.unit || "pcs",
                datasheetUrl: it.datasheetUrl || "",
                componentClass: it.componentClass || "",
                mergedIntoUid: "",
                color_bands_locked: Boolean(
                  it.color_bands_locked ||
                    (it.resistorAnalyzer && it.resistorAnalyzer.color_bands_locked)
                ),
                resistorAnalyzer: this.buildInitialResistorAnalyzer(it),
                ocrText: it.ocrText || it.detected_ocr || "",
                detected_ocr: it.ocrText || it.detected_ocr || "",
                boxes: normBoxes,
              };
            });
            this.itemFootprints = map;
            this.itemMetaMap = meta;
            if (parsed.length > 0) {
              this.initialServerCount = parsed.length;
              this.batchTotal = parsed.length;
              this.footprintValue = map[0].id || this.footprintValue;
              this.previewImageUrl = map[0].imageUrl || this.previewImageUrl;
              this.previewLibrary = map[0].library || this.previewLibrary;
              this.activeDomain = this.effectivePluginType(0);
              if (this.activeDomain === "fasteners" && parsed.length > 1 && this.stagedImageUrl) {
                this.saveAsCollection = true;
                const suggCol = this.suggestCollectionName();
                if (suggCol) this.collectionName = suggCol;
              }
            }
          }
        }
      } catch (_err) {}

      let serverSnap = null;
      try {
        const rawSaved = this.$el.dataset.savedInspectorState;
        if (rawSaved) {
          const parsedSaved = JSON.parse(rawSaved);
          if (
            parsedSaved &&
            typeof parsedSaved === "object" &&
            (!this.jobId || !parsedSaved.jobId || parsedSaved.jobId === this.jobId)
          ) {
            serverSnap = parsedSaved;
          }
        }
      } catch (_err) {}

      let localSnap = null;
      if (this.jobId) {
        try {
          const rawLocal = localStorage.getItem(
            window.beakerInspectorStorageKey(this.userId)
          );
          if (rawLocal) {
            const parsedLocal = JSON.parse(rawLocal);
            if (
              parsedLocal &&
              typeof parsedLocal === "object" &&
              parsedLocal.jobId === this.jobId
            ) {
              localSnap = parsedLocal;
            }
          }
        } catch (_err) {}
      }

      const serverTs = serverSnap ? Number(serverSnap.updatedAt) || 0 : -1;
      const localTs = localSnap ? Number(localSnap.updatedAt) || 0 : -1;
      const chosenSnap = localTs >= serverTs ? localSnap || serverSnap : serverSnap;
      const localWasNewer = Boolean(localSnap && localTs > serverTs);

      if (chosenSnap) {
        this.applySavedSnapshot(chosenSnap);
      }
      this.syncErrorBannerDomState();

      let contextMutated = false;
      const explicitLoc = (this.$el.dataset.explicitLocation || "").trim();
      if (explicitLoc) {
        this.items.forEach((it) => {
          if (it && !it.storageLocationId) {
            it.storageLocationId = explicitLoc;
            contextMutated = true;
          }
        });
      }
      const prefillVal = (this.$el.dataset.prefillValue || "").trim();
      if (prefillVal && this.items[this.currentIndex] && !this.items[this.currentIndex].value) {
        this.items[this.currentIndex].value = prefillVal;
        this.items[this.currentIndex].accordionOpen = true;
        contextMutated = true;
      }

      if (this.stagedImageUrl) {
        const img = new Image();
        img.onload = () => {
          this.macroImageLoaded = true;
          if (img.naturalWidth > 0 && img.naturalHeight > 0) {
            this.imageNaturalWidth = img.naturalWidth;
            this.imageNaturalHeight = img.naturalHeight;
          }
          for (let i = 0; i < this.items.length; i++) {
            const item = this.items[i];
            if (
              item &&
              this.isResistorItem(i) &&
              (!item.resistorAnalyzer || !item.resistorAnalyzer.scannedOnce)
            ) {
              this.scanResistorItemCrop(i, { applyToFields: true, renderPreview: false });
            }
          }
          this.$nextTick(() => this.renderMacroCrop());
        };
        img.src = this.stagedImageUrl;
        this.macroSourceImg = img;
      }

      this._onMacroSyncBound = (ev) => {
        if (!ev.detail || typeof ev.detail.group !== "number") return;
        const g = ev.detail.group;
        const it = this.items[g - 1];
        if (it) {
          this.boxCursorByUid = {
            ...this.boxCursorByUid,
            [it.uid]: Number(ev.detail.cursor) || 0,
          };
        }
        this.$nextTick(() => this.renderMacroCrop());
        this.scheduleSaveState(false);
      };
      window.addEventListener("beaker-macro-sync-cursor", this._onMacroSyncBound);

      for (let i = 0; i < this.items.length; i++) {
        const fid = this.fpIdFor(i);
        const fimg = this.fpImgFor(i);
        if (fid && !fimg) {
          this.lookupForIndex(i, fid);
        }
      }

      this._onApplyValBound = (ev) => {
        if (!ev.detail || !ev.detail.value) return;
        if (this.items[this.currentIndex]) {
          this.items[this.currentIndex].value = ev.detail.value;
          this.items[this.currentIndex].accordionOpen = true;
        }
        const activeValEl = document.getElementById(`inspector-val-${this.currentIndex}`);
        if (activeValEl) {
          activeValEl.value = ev.detail.value;
          const detailsEl = activeValEl.closest("details");
          if (detailsEl) detailsEl.open = true;
        } else if (this.$refs.valueInput) {
          this.$refs.valueInput.value = ev.detail.value;
        }
        this.scheduleSaveState(true);
      };
      window.addEventListener("beaker-apply-value", this._onApplyValBound);

      this._onPageHideBound = () => {
        this.syncStateToServer(true);
      };
      this._onVisChangeBound = () => {
        if (document.visibilityState === "hidden") {
          this.syncStateToServer(true);
        }
      };
      window.addEventListener("pagehide", this._onPageHideBound);
      document.addEventListener("visibilitychange", this._onVisChangeBound);

      this.inspectorHydrated = true;
      this.persistLocalSnapshot();
      if (localWasNewer || contextMutated) {
        this.syncStateToServer(false);
      }

      this.$nextTick(() => {
        this.lockInspectorViewportScroll();
        this.syncAccordionDomState();
        if (this.$refs.inspectorScrollEl && this.inspectorScrollTop > 0) {
          this.$refs.inspectorScrollEl.scrollTop = this.inspectorScrollTop;
        }
        if (this.stageViewport && (this.stageViewport.zoomScale > 1.005 || Object.keys(this.stageViewport.groupCursorMap || {}).length > 0)) {
          window.dispatchEvent(
            new CustomEvent("beaker-stage-restore-viewport", {
              detail: this.stageViewport,
            })
          );
        }
      });
    },

    destroy() {
      if (this.saveTimer) {
        clearTimeout(this.saveTimer);
        this.saveTimer = null;
      }
      if (!this.isDismissing && !this.isSubmitting && this.inspectorHydrated) {
        this.syncStateToServer(true);
      }
      if (this._onPageHideBound) {
        window.removeEventListener("pagehide", this._onPageHideBound);
      }
      if (this._onVisChangeBound) {
        document.removeEventListener("visibilitychange", this._onVisChangeBound);
      }
      if (this._onMacroSyncBound) {
        window.removeEventListener("beaker-macro-sync-cursor", this._onMacroSyncBound);
      }
      if (this._onApplyValBound) {
        window.removeEventListener("beaker-apply-value", this._onApplyValBound);
      }
    },

    activeMacroBoxes() {
      const it = this.items[this.currentIndex];
      if (it && Array.isArray(it.boxes) && it.boxes.length > 0) {
        return it.boxes.map((b, i) => ({
          idx: i,
          group: this.currentIndex + 1,
          xmin: b.x,
          ymin: b.y,
          xmax: b.x + b.w,
          ymax: b.y + b.h,
        }));
      }
      if (this.stagedImageUrl) {
        return [{ idx: 0, group: this.currentIndex + 1, xmin: 0, ymin: 0, xmax: 1, ymax: 1 }];
      }
      return [];
    },

    hasActiveMacroCrop() {
      return Boolean(this.stagedImageUrl && this.activeMacroBoxes().length > 0);
    },

    currentMacroBox() {
      const list = this.activeMacroBoxes();
      if (!list.length) return null;
      const cur = this.activeBoxIndexFor(this.currentIndex) % list.length;
      return list[cur];
    },

    macroInstanceLabel() {
      const list = this.activeMacroBoxes();
      const cur = this.activeBoxIndexFor(this.currentIndex) % Math.max(1, list.length);
      return window.beakerT("capture.macro_instance_badge", {
        current: cur + 1,
        total: list.length,
      });
    },

    stepMacroBox(delta) {
      const it = this.items[this.currentIndex];
      const list = this.activeMacroBoxes();
      if (!it || list.length <= 1) return;
      const prev = this.activeBoxIndexFor(this.currentIndex);
      const next = ((prev + delta) % list.length + list.length) % list.length;
      this.boxCursorByUid = { ...this.boxCursorByUid, [it.uid]: next };
      this.resetLoupeViewportState(false);
      this.$nextTick(() => this.renderMacroCrop());
      const box = list[next];
      if (box) {
        window.dispatchEvent(
          new CustomEvent("beaker-stage-focus-box", {
            detail: { box, toggle: false },
          })
        );
      }
      this.scheduleSaveState(false);
    },

    rotateMacroCrop() {
      this.macroRotation = (this.macroRotation + 90) % 360;
      this.resetLoupeViewportState(false);
      this.$nextTick(() => this.renderMacroCrop());
      this.scheduleSaveState(false);
    },

    toggleMacroContrast() {
      this.macroHighContrast = !this.macroHighContrast;
      this.scheduleSaveState(false);
    },

    focusMacroInStage(toggle = false) {
      const box = this.currentMacroBox();
      if (!box) return;
      window.dispatchEvent(
        new CustomEvent("beaker-stage-focus-box", {
          detail: { box, toggle },
        })
      );
    },

    renderHeaderCrop() {
      const canvas = this.$refs.headerCropCanvas;
      const img = this.macroSourceImg;
      if (!canvas || !img || !this.macroImageLoaded) return;

      const iw = img.naturalWidth || img.width;
      const ih = img.naturalHeight || img.height;
      if (!iw || !ih) return;

      const box = this.fullImageSelected
        ? { xmin: 0, ymin: 0, xmax: 1, ymax: 1 }
        : this.currentMacroBox() || { xmin: 0, ymin: 0, xmax: 1, ymax: 1 };

      const xmin = Math.max(0, Math.min(1, Number(box.xmin) || 0));
      const ymin = Math.max(0, Math.min(1, Number(box.ymin) || 0));
      const xmax = Math.max(xmin + 0.015, Math.min(1, Number(box.xmax) || 1));
      const ymax = Math.max(ymin + 0.015, Math.min(1, Number(box.ymax) || 1));

      const isFullFrame = xmin <= 0.005 && ymin <= 0.005 && xmax >= 0.995 && ymax >= 0.995;
      const padX = isFullFrame ? 0 : (xmax - xmin) * 0.08;
      const padY = isFullFrame ? 0 : (ymax - ymin) * 0.08;

      const x0 = Math.max(0, xmin - padX);
      const y0 = Math.max(0, ymin - padY);
      const x1 = Math.min(1, xmax + padX);
      const y1 = Math.min(1, ymax + padY);

      const sx = x0 * iw;
      const sy = y0 * ih;
      const sw = Math.max(1, (x1 - x0) * iw);
      const sh = Math.max(1, (y1 - y0) * ih);

      const cssSize = 54;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const pxSize = Math.round(cssSize * dpr);
      canvas.width = pxSize;
      canvas.height = pxSize;
      canvas.style.width = `${cssSize}px`;
      canvas.style.height = `${cssSize}px`;

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.clearRect(0, 0, pxSize, pxSize);
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      const scale = Math.min(pxSize / sw, pxSize / sh);
      const dw = Math.max(1, Math.round(sw * scale));
      const dh = Math.max(1, Math.round(sh * scale));
      const dx = Math.round((pxSize - dw) / 2);
      const dy = Math.round((pxSize - dh) / 2);
      ctx.drawImage(img, sx, sy, sw, sh, dx, dy, dw, dh);
    },

    computeLoupeMetrics(params = {}) {
      const iw = Math.max(1, Number(params.iw) || 1);
      const ih = Math.max(1, Number(params.ih) || 1);
      const stageW = Math.max(120, Number(params.stageW) || 680);
      const stageH = Math.max(100, Number(params.stageH) || 480);
      const box = params.box || { xmin: 0, ymin: 0, xmax: 1, ymax: 1 };
      const rot = (((Number(params.rotationDeg) || 0) % 360) + 360) % 360;

      const availW = Math.max(120, stageW - 16);
      const availH = Math.max(100, stageH - 16);
      const fitScale = Math.min(availW / iw, availH / ih);

      const xmin = Math.max(0, Math.min(1, Number(box.xmin) || 0));
      const ymin = Math.max(0, Math.min(1, Number(box.ymin) || 0));
      const xmax = Math.max(xmin + 0.015, Math.min(1, Number(box.xmax) || 1));
      const ymax = Math.max(ymin + 0.015, Math.min(1, Number(box.ymax) || 1));

      const isFullFrame = xmin <= 0.005 && ymin <= 0.005 && xmax >= 0.995 && ymax >= 0.995;
      const padX = isFullFrame ? 0 : (xmax - xmin) * 0.05;
      const padY = isFullFrame ? 0 : (ymax - ymin) * 0.05;

      const x0 = Math.max(0, xmin - padX);
      const y0 = Math.max(0, ymin - padY);
      const x1 = Math.min(1, xmax + padX);
      const y1 = Math.min(1, ymax + padY);

      const sx = x0 * iw;
      const sy = y0 * ih;
      const sw = Math.max(1, (x1 - x0) * iw);
      const sh = Math.max(1, (y1 - y0) * ih);

      const swapped = rot === 90 || rot === 270;
      const effW = swapped ? sh : sw;
      const effH = swapped ? sw : sh;

      const cropFitScale = Math.min(availW / effW, availH / effH);
      const initialScale = Math.max(fitScale, cropFitScale);
      const baseCssW = Math.max(64, Math.round(effW * initialScale));
      const baseCssH = Math.max(64, Math.round(effH * initialScale));

      return {
        availW,
        availH,
        fitScale,
        cropFitScale,
        initialScale,
        sx,
        sy,
        sw,
        sh,
        rot,
        swapped,
        effW,
        effH,
        baseCssW,
        baseCssH,
      };
    },

    loupeStageDimensions() {
      const well = this.$refs && this.$refs.macroWell;
      const stage = this.$refs && this.$refs.inspectorStageEl;
      const fallbackW = typeof window !== "undefined" && window.innerWidth < 768 ? 345 : 680;
      const fallbackH = typeof window !== "undefined" && window.innerWidth < 768 ? 240 : 480;
      const w =
        (well && well.clientWidth > 60 && well.clientWidth) ||
        (stage && stage.clientWidth > 60 && stage.clientWidth) ||
        fallbackW;
      const h =
        (well && well.clientHeight > 60 && well.clientHeight) ||
        (stage && stage.clientHeight > 60 && stage.clientHeight) ||
        fallbackH;
      return { stageW: w, stageH: h };
    },

    loupeCanPan() {
      return true;
    },

    loupeTransformStyle() {
      const s = Math.max(0.1, Number(this.loupeZoomFactor) || 1);
      const x = Math.round((Number(this.loupePanX) || 0) * 100) / 100;
      const y = Math.round((Number(this.loupePanY) || 0) * 100) / 100;
      const sizeCss =
        this.loupeBaseCssW > 0 && this.loupeBaseCssH > 0
          ? `width: ${this.loupeBaseCssW}px; height: ${this.loupeBaseCssH}px; `
          : "";
      return `${sizeCss}transform: translate(${x}px, ${y}px) scale(${s.toFixed(4)});`;
    },

    clampLoupePan(nx, ny, zoomFactor = this.loupeZoomFactor) {
      const f = Math.max(0.1, Number(zoomFactor) || 1);
      const w = Math.max(64, Number(this.loupeBaseCssW) || 320);
      const h = Math.max(64, Number(this.loupeBaseCssH) || 240);
      const maxPanX = w * f * 0.5;
      const maxPanY = h * f * 0.5;
      return {
        x: Math.max(-maxPanX, Math.min(maxPanX, Number(nx) || 0)),
        y: Math.max(-maxPanY, Math.min(maxPanY, Number(ny) || 0)),
      };
    },

    zoomLoupeAboutPoint(targetFactor, px, py, animate = false) {
      const { stageW, stageH } = this.loupeStageDimensions();
      const oldFactor = Math.max(0.1, Number(this.loupeZoomFactor) || 1);
      const minF = this.minLoupeZoomFactor();
      const maxF = this.maxLoupeZoomFactor();
      const nextFactor = Math.max(minF, Math.min(maxF, Number(targetFactor) || 1));

      if (Math.abs(nextFactor - 1) <= 0.005 && Math.abs(this.loupePanX) <= 0.5 && Math.abs(this.loupePanY) <= 0.5) {
        if (animate) this.triggerLoupeTransition();
        this.loupeZoomFactor = 1;
        this.loupePanX = 0;
        this.loupePanY = 0;
        return;
      }

      const relX = px - stageW / 2;
      const relY = py - stageH / 2;
      const rawPanX = relX - ((relX - this.loupePanX) / oldFactor) * nextFactor;
      const rawPanY = relY - ((relY - this.loupePanY) / oldFactor) * nextFactor;
      const clamped = this.clampLoupePan(rawPanX, rawPanY, nextFactor);

      if (animate) this.triggerLoupeTransition();
      this.loupeZoomFactor = nextFactor;
      this.loupePanX = clamped.x;
      this.loupePanY = clamped.y;
    },

    stepLoupeZoom(direction) {
      const { stageW, stageH } = this.loupeStageDimensions();
      const step = direction > 0 ? 1.45 : 1 / 1.45;
      this.zoomLoupeAboutPoint((Number(this.loupeZoomFactor) || 1) * step, stageW / 2, stageH / 2, true);
    },

    onLoupeWheel(event) {
      const well = this.$refs && this.$refs.macroWell;
      if (!well) return;
      const rect = well.getBoundingClientRect();
      const px = event.clientX - rect.left;
      const py = event.clientY - rect.top;
      const factor = -event.deltaY > 0 ? 1.18 : 1 / 1.18;
      this.loupeAnimating = false;
      this.zoomLoupeAboutPoint((Number(this.loupeZoomFactor) || 1) * factor, px, py, false);
    },

    onLoupePointerDown(event) {
      if (event.pointerType === "mouse" && event.button !== 0 && event.button !== 1) return;
      if (event.pointerType === "mouse" && event.button === 1) {
        event.preventDefault();
      }
      if (!this.loupePointers) this.loupePointers = new Map();
      this.loupePointers.set(event.pointerId, { x: event.clientX, y: event.clientY });

      if (this.loupePointers.size === 2) {
        const pts = Array.from(this.loupePointers.values());
        const wellRect =
          this.$refs && this.$refs.macroWell
            ? this.$refs.macroWell.getBoundingClientRect()
            : { left: 0, top: 0 };
        this.loupePinchStart = {
          dist: Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y)),
          factor: Number(this.loupeZoomFactor) || 1,
          midX: (pts[0].x + pts[1].x) / 2 - wellRect.left,
          midY: (pts[0].y + pts[1].y) / 2 - wellRect.top,
        };
        this.loupeDragStart = null;
        this.loupeAnimating = false;
      } else if (this.loupePointers.size === 1) {
        this.loupeDragStart = {
          pointerId: event.pointerId,
          startX: event.clientX,
          startY: event.clientY,
          originPanX: Number(this.loupePanX) || 0,
          originPanY: Number(this.loupePanY) || 0,
          captured: false,
        };
        this.loupeAnimating = false;
      }
    },

    onLoupePointerMove(event) {
      if (!this.loupePointers || !this.loupePointers.has(event.pointerId)) return;
      this.loupePointers.set(event.pointerId, { x: event.clientX, y: event.clientY });

      if (this.loupePointers.size === 2 && this.loupePinchStart) {
        event.preventDefault();
        const pts = Array.from(this.loupePointers.values());
        const dist = Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
        const nextFactor = this.loupePinchStart.factor * (dist / this.loupePinchStart.dist);
        this.zoomLoupeAboutPoint(nextFactor, this.loupePinchStart.midX, this.loupePinchStart.midY, false);
        return;
      }

      if (this.loupeDragStart && this.loupeDragStart.pointerId === event.pointerId) {
        const dx = event.clientX - this.loupeDragStart.startX;
        const dy = event.clientY - this.loupeDragStart.startY;
        if (!this.loupeDragStart.captured && Math.hypot(dx, dy) > 3) {
          this.loupeDragStart.captured = true;
          this.loupeIsPanning = true;
          if (this.$refs && this.$refs.macroWell && this.$refs.macroWell.setPointerCapture) {
            try {
              this.$refs.macroWell.setPointerCapture(event.pointerId);
            } catch (_err) {}
          }
        }
        if (this.loupeDragStart.captured) {
          event.preventDefault();
          const clamped = this.clampLoupePan(
            this.loupeDragStart.originPanX + dx,
            this.loupeDragStart.originPanY + dy,
            this.loupeZoomFactor
          );
          this.loupePanX = clamped.x;
          this.loupePanY = clamped.y;
        }
      }
    },

    onLoupePointerUp(event) {
      if (this.loupePointers) {
        this.loupePointers.delete(event.pointerId);
      }
      if (this.loupeDragStart && this.loupeDragStart.pointerId === event.pointerId) {
        if (
          this.loupeDragStart.captured &&
          this.$refs &&
          this.$refs.macroWell &&
          this.$refs.macroWell.releasePointerCapture
        ) {
          try {
            this.$refs.macroWell.releasePointerCapture(event.pointerId);
          } catch (_err) {}
        }
        this.loupeDragStart = null;
      }
      if (!this.loupePointers || this.loupePointers.size < 2) {
        this.loupePinchStart = null;
      }
      if (!this.loupePointers || this.loupePointers.size === 0) {
        this.loupeIsPanning = false;
      }
    },

    onStageWindowResize() {
      this.lockInspectorViewportScroll();
      if (this.stageViewMode === "loupe") {
        this.$nextTick(() => this.renderMacroCrop());
      }
    },

    renderMacroCrop() {
      this.lockInspectorViewportScroll();
      this.renderHeaderCrop();
      const canvas = this.$refs.macroCanvas;
      const img = this.macroSourceImg;
      const box = this.currentMacroBox();
      if (!canvas || !img || !this.macroImageLoaded || !box) return;

      const iw = img.naturalWidth || img.width;
      const ih = img.naturalHeight || img.height;
      if (!iw || !ih) return;

      const { stageW, stageH } = this.loupeStageDimensions();
      const metrics = this.computeLoupeMetrics({
        iw,
        ih,
        stageW,
        stageH,
        box,
        rotationDeg: this.macroRotation,
      });

      this.loupeBaseFitScale = metrics.fitScale;
      this.loupeCropFitScale = metrics.initialScale;
      this.loupeBaseCssW = metrics.baseCssW;
      this.loupeBaseCssH = metrics.baseCssH;

      const clampedPan = this.clampLoupePan(this.loupePanX, this.loupePanY, this.loupeZoomFactor);
      this.loupePanX = clampedPan.x;
      this.loupePanY = clampedPan.y;

      const dpr = Math.min((typeof window !== "undefined" && window.devicePixelRatio) || 1, 2);
      const maxBackingPx = 2200;
      const desiredScale = Math.min(
        maxBackingPx / Math.max(metrics.effW, metrics.effH),
        Math.max((metrics.baseCssW * dpr) / metrics.effW, 2.0)
      );
      const backingW = Math.max(metrics.baseCssW, Math.round(metrics.effW * desiredScale));
      const backingH = Math.max(metrics.baseCssH, Math.round(metrics.effH * desiredScale));

      canvas.width = backingW;
      canvas.height = backingH;
      canvas.style.width = `${metrics.baseCssW}px`;
      canvas.style.height = `${metrics.baseCssH}px`;

      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.save();
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.imageSmoothingEnabled = true;
      ctx.imageSmoothingQuality = "high";
      ctx.translate(canvas.width / 2, canvas.height / 2);
      ctx.rotate((metrics.rot * Math.PI) / 180);
      const drawW = metrics.swapped ? canvas.height : canvas.width;
      const drawH = metrics.swapped ? canvas.width : canvas.height;
      ctx.drawImage(
        img,
        metrics.sx,
        metrics.sy,
        metrics.sw,
        metrics.sh,
        -drawW / 2,
        -drawH / 2,
        drawW,
        drawH
      );
      ctx.restore();
    },

    focusGroup(groupIdx) {
      this.selectItem(Math.max(0, (Number(groupIdx) || 1) - 1));
    },

    onInspectorKeyup(event) {
      if (!event || event.code === "Space" || event.key === " ") {
        this.spacePressed = false;
      }
    },

    toggleCurrentItemIgnore() {
      if (this.items.length > 1) {
        this.toggleBatchItem(this.currentIndex);
        return;
      }
      const btn =
        this.$el &&
        this.$el.querySelector('button[hx-post="/items/capture/jobs/dismiss"].btn-danger');
      if (btn && typeof btn.click === "function") {
        btn.click();
      }
    },

    submitReviewForm() {
      if (this.selectedBatchCount === 0 || this.aiJobRunning) return;
      const form = this.$el && this.$el.querySelector("form");
      if (form) {
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit();
        } else {
          const btn = form.querySelector('button[type="submit"]');
          if (btn) btn.click();
        }
      }
    },

    onInspectorKeydown(event) {
      if (this.isAiAnalyzing()) {
        return;
      }
      const isTyping = window.beakerIsTypingFocused(event);

      if (event.key === "Escape") {
        if (window.BeakerShortcuts && window.BeakerShortcuts.isOpen()) {
          event.preventDefault();
          window.BeakerShortcuts.close();
          return;
        }
        if (this.drawBoxMode) {
          event.preventDefault();
          this.drawBoxMode = false;
          return;
        }
        if (this.aiNoteOpen) {
          event.preventDefault();
          this.aiNoteOpen = false;
          return;
        }
        if (this.$refs && this.$refs.fpDialog && this.$refs.fpDialog.open) {
          event.preventDefault();
          this.$refs.fpDialog.close();
          return;
        }
        if (this.$refs && this.$refs.reanalyzeConfirmDialog && this.$refs.reanalyzeConfirmDialog.open) {
          event.preventDefault();
          this.$refs.reanalyzeConfirmDialog.close();
          return;
        }
        if (isTyping) {
          if (document.activeElement && typeof document.activeElement.blur === "function") {
            document.activeElement.blur();
          }
          return;
        }
        if (this.stageViewMode === "loupe") {
          event.preventDefault();
          this.setStageViewMode("overview");
          return;
        }
        if (!this.fullImageSelected && this.hasActiveBox(this.currentIndex)) {
          event.preventDefault();
          this.selectFullImageOverview();
        }
        return;
      }

      const modalOpen = Boolean(
        this.$refs &&
          ((this.$refs.fpDialog && this.$refs.fpDialog.open) ||
            (this.$refs.reanalyzeConfirmDialog && this.$refs.reanalyzeConfirmDialog.open))
      );

      if ((event.metaKey || event.ctrlKey) && event.key === "Enter" && !modalOpen) {
        event.preventDefault();
        this.submitReviewForm();
        return;
      }

      if (isTyping) {
        return;
      }

      if ((event.metaKey || event.ctrlKey) && !event.shiftKey && event.key.toLowerCase() === "z") {
        if (this.undoDeleteActiveBox()) {
          event.preventDefault();
        }
        return;
      }

      if (event.metaKey || event.ctrlKey) {
        return;
      }

      if (event.altKey) {
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          this.prevItem();
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          this.nextItem();
        }
        return;
      }

      if (modalOpen) {
        return;
      }

      const tag = event.target && event.target.tagName ? event.target.tagName.toLowerCase() : "";
      if (event.code === "Space" || event.key === " ") {
        this.spacePressed = true;
        if (tag !== "button") {
          event.preventDefault();
        }
        return;
      }

      if (event.key === "?" && window.BeakerShortcuts) {
        event.preventDefault();
        window.BeakerShortcuts.toggle("review");
        return;
      }

      if ((event.shiftKey && event.key === "ArrowLeft") || event.key === "[") {
        event.preventDefault();
        this.stepMacroBox(-1);
        return;
      }
      if ((event.shiftKey && event.key === "ArrowRight") || event.key === "]") {
        event.preventDefault();
        this.stepMacroBox(1);
        return;
      }

      if (event.key === "ArrowLeft") {
        event.preventDefault();
        this.prevItem();
        return;
      }
      if (event.key === "ArrowRight") {
        event.preventDefault();
        this.nextItem();
        return;
      }

      if (event.key === "Delete" || event.key === "Backspace") {
        if (!this.fullImageSelected && this.hasActiveBox(this.currentIndex)) {
          event.preventDefault();
          this.deleteActiveBox();
        }
        return;
      }

      if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        this.stepStageZoom(1);
        return;
      }
      if (event.key === "-") {
        event.preventDefault();
        this.stepStageZoom(-1);
        return;
      }

      if (/^[1-9]$/.test(event.key)) {
        const toks = typeof this.ocrTokensFor === "function" ? this.ocrTokensFor(this.currentIndex) : [];
        const tok = toks[Number(event.key) - 1];
        if (tok) {
          event.preventDefault();
          this.applyOcrToken(this.currentIndex, tok.value);
        }
        return;
      }

      const k = event.key.toLowerCase();
      if (k === "m") {
        event.preventDefault();
        this.toggleStageViewMode();
      } else if (k === "n") {
        event.preventDefault();
        this.toggleDrawBoxMode();
      } else if (k === "z") {
        event.preventDefault();
        this.focusMacroInStage(true);
      } else if (k === "r") {
        event.preventDefault();
        this.rotateMacroCrop();
      } else if (k === "c") {
        event.preventDefault();
        this.toggleMacroContrast();
      } else if (k === "0" || k === "f") {
        event.preventDefault();
        this.resetStageZoom();
      } else if (k === "s") {
        if (!this.drawBoxMode && this.itemBoxCount(this.currentIndex) > 1 && this.isIncluded(this.currentIndex)) {
          event.preventDefault();
          this.splitActiveBox();
        }
      } else if (k === "a") {
        if (
          this.canAnalyzeCrop(this.currentIndex) &&
          !this.fullImageSelected &&
          !this.itemField(this.currentIndex, "analyzingCrop")
        ) {
          event.preventDefault();
          this.analyzeActiveCrop(this.currentIndex);
        }
      } else if (k === "i") {
        event.preventDefault();
        this.toggleCurrentItemIgnore();
      }
    },

    async onFootprintInput(idx, val) {
      const clean = String(val || "");
      if (this.items[idx]) {
        this.items[idx].footprint = clean;
      }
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
        if (this.items[idx]) {
          this.items[idx].imageUrl = "";
          this.items[idx].library = "";
        }
        this.itemFootprints = {
          ...this.itemFootprints,
          [idx]: { id: "", imageUrl: "", library: "" },
        };
        if (idx === 0) {
          this.previewImageUrl = "";
          this.previewLibrary = "";
        }
        this.scheduleSaveState(false);
        return;
      }
      try {
        const res = await fetch(`/api/footprints/resolve?id=${encodeURIComponent(val.trim())}`);
        if (!res.ok) return;
        const data = await res.json();
        if (data.found && data.footprint) {
          const img = data.footprint.image_url || "";
          const lib = data.footprint.library || "";
          if (this.items[idx]) {
            this.items[idx].footprint = val.trim();
            this.items[idx].imageUrl = img;
            this.items[idx].library = lib;
          }
          this.itemFootprints = {
            ...this.itemFootprints,
            [idx]: { id: val.trim(), imageUrl: img, library: lib },
          };
          if (idx === 0) {
            this.previewImageUrl = img;
            this.previewLibrary = lib;
          }
          this.scheduleSaveState(false);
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
      const currVal = this.fpIdFor(safeIdx).trim();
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
      if (this.items[idx]) {
        this.items[idx].footprint = fp.id;
        this.items[idx].imageUrl = fp.image_url || "";
        this.items[idx].library = fp.library || "";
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
      this.scheduleSaveState(true);
    },
  }));

  // -----------------------------------------------------------------------
  // Multimodal Component Capture Controller (Camera, Upload & Live Webcam)
  // -----------------------------------------------------------------------
  Alpine.data("multimodalCapture", () => ({
    captureDomain: "electronics",
    inputMode: "photo",
    autoSubmitPhoto: false,
    autoLlmOnEmpty: true,
    photoSubmitting: false,
    noteExpanded: false,
    dragOver: false,
    previewUrl: "",
    previewLabel: "",
    objectUrl: null,
    webcamDataUrl: "",
    webcamActive: false,
    webcamError: "",
    mediaStream: null,
    preScanResistors: [],
    preScanJson: "",
    preScanOnlyFlag: "",
    preScanSeq: 0,
    preScanInFlight: null,
    _lastDropFile: null,
    _lastDropAt: 0,
    manualFootprint: "",
    manualFpImg: "",
    manualFpLib: "",
    manualFpOptions: [],
    manualPreviewUrl: "",
    manualPreviewLabel: "",
    manualObjectUrl: null,
    manualStagedImageUrl: "",
    manualCategorySlug: "",
    manualDescription: "",
    manualUnit: "pcs",
    domainCaptureConfig: {},
    barcodeCode: "",
    barcodeStatus: "",
    barcodeError: false,
    barcodeCameraActive: false,
    _barcodeCam: null,

    get currentCaptureConfig() {
      return (
        (this.domainCaptureConfig && this.domainCaptureConfig[this.captureDomain]) || {
          modes: ["photo", "text", "manual"],
          default: "photo",
          barcode_target: null,
        }
      );
    },

    get currentBarcodeTarget() {
      return this.currentCaptureConfig.barcode_target || "";
    },

    get currentLookupProvider() {
      return this.currentCaptureConfig.lookup_provider || "";
    },

    get currentLookupTarget() {
      return this.currentCaptureConfig.lookup_target || "form";
    },

    get currentLookupAuto() {
      return Boolean(this.currentCaptureConfig.lookup_auto);
    },

    isModeEnabled(mode) {
      const modes = this.currentCaptureConfig.modes;
      return Array.isArray(modes) ? modes.includes(mode) : mode !== "barcode";
    },

    init() {
      const ds = (this.$el && this.$el.dataset) || {};
      const uid = ds.userId || "1";
      if (ds.clearInspectorOnInit !== "false") {
        window.beakerClearCaptureInspectorState(uid);
      }
      const initDom = String(ds.captureDomain || "electronics").trim().toLowerCase();
      if (initDom) {
        this.captureDomain = initDom;
      }
      if (ds.captureConfig) {
        try {
          const parsed = JSON.parse(ds.captureConfig);
          if (parsed && typeof parsed === "object") {
            this.domainCaptureConfig = parsed;
          }
        } catch (_err) {
          this.domainCaptureConfig = {};
        }
      }
      this.autoSubmitPhoto = ds.autoSubmitPhoto === "true";
      if (ds.autoLlmEmpty === "false") {
        this.autoLlmOnEmpty = false;
      } else if (ds.autoLlmEmpty === "true") {
        this.autoLlmOnEmpty = true;
      }
      if (["text", "manual", "photo", "barcode"].includes(ds.initialMode)) {
        this.inputMode = ds.initialMode;
      }
      if (ds.initialNoteOpen === "true") {
        this.noteExpanded = true;
      }
      const resetBusy = () => {
        this.photoSubmitting = false;
      };
      if (this.$el) {
        this.$el.addEventListener("htmx:responseError", resetBusy);
        this.$el.addEventListener("htmx:sendError", resetBusy);
        this.$el.addEventListener("htmx:configRequest", (ev) => {
          if (this.inputMode === "photo" && this.preScanJson && ev && ev.detail && ev.detail.parameters) {
            ev.detail.parameters.prescan_resistors_json = this.preScanJson;
            ev.detail.parameters.prescan_only = this.preScanOnlyFlag || "true";
          }
        });
      }
      if (window && typeof window.addEventListener === "function") {
        window.addEventListener("pageshow", resetBusy);
        window.addEventListener("beaker:forbidden", resetBusy);
      }
    },

    onCaptureFormSubmit() {
      const ds = (this.$el && this.$el.dataset) || {};
      const uid = ds.userId || "1";
      window.beakerClearCaptureInspectorState(uid);
    },

    setCaptureDomain(dom) {
      const clean = String(dom || "").trim().toLowerCase();
      if (!clean) return;
      this.captureDomain = clean;
      this.stopBarcodeCamera();
      this.barcodeStatus = "";
      this.barcodeError = false;
      if (dom !== "electronics") {
        this.preScanResistors = [];
        this.preScanJson = "";
        this.preScanOnlyFlag = "";
      }
      if (!this.isModeEnabled(this.inputMode)) {
        this.setInputMode(this.currentCaptureConfig.default || "photo");
      }
    },

    setInputMode(mode) {
      this.inputMode = mode;
      this.photoSubmitting = false;
      if (mode !== "photo") {
        this.stopWebcam();
        this.dragOver = false;
      }
      if (mode !== "barcode") {
        this.stopBarcodeCamera();
      }
    },

    async toggleBarcodeCamera() {
      if (this.barcodeCameraActive) {
        await this.stopBarcodeCamera();
      } else {
        await this.startBarcodeCamera();
      }
    },

    async startBarcodeCamera() {
      this.barcodeError = false;
      this.barcodeStatus = "";
      if (!window.BeakerScanner) {
        this.barcodeError = true;
        this.barcodeStatus = window.beakerT("scanner.error_camera");
        return;
      }
      try {
        this.barcodeCameraActive = true;
        await this.$nextTick();
        this._barcodeCam = window.BeakerScanner.createSession("capture-barcode-reader", {
          mode: "auto",
          onDetected: async (text) => {
            const code = String(text || "").trim();
            await this.stopBarcodeCamera();
            if (code) {
              this.barcodeCode = code;
              this.barcodeError = false;
              this.barcodeStatus = window.beakerT("capture.barcode_detected", { code });
              this.submitBarcodeCode();
            }
          },
        });
        await this._barcodeCam.start();
      } catch (_err) {
        this.barcodeCameraActive = false;
        this.barcodeError = true;
        this.barcodeStatus = window.beakerT("scanner.error_camera");
      }
    },

    async stopBarcodeCamera() {
      if (this._barcodeCam) {
        try {
          await this._barcodeCam.stop();
        } catch (_e) {
          /* ignore stop race */
        }
      }
      this._barcodeCam = null;
      this.barcodeCameraActive = false;
    },

    submitBarcodeCode() {
      const code = String(this.barcodeCode || "").trim();
      if (!code) return;
      if (this.currentLookupProvider && this.currentLookupAuto) {
        this.submitBarcodeLookup();
      } else if (this.currentBarcodeTarget && this.isModeEnabled("manual")) {
        this.applyBarcodeToTarget();
      } else {
        this.submitBarcodeToAi();
      }
    },

    async submitBarcodeLookup() {
      const code = String(this.barcodeCode || "").trim();
      const provider = this.currentLookupProvider;
      if (!code || !provider) return;

      if (this.currentLookupTarget === "review") {
        const form = document.getElementById("capture-lookup-form");
        if (!form) return;
        const qInput = form.querySelector('input[name="query"]');
        const pInput = form.querySelector('input[name="provider"]');
        const dInput = form.querySelector('input[name="plugin_type"]');
        if (qInput) qInput.value = code;
        if (pInput) pInput.value = provider;
        if (dInput) dInput.value = this.captureDomain;
        if (typeof form.requestSubmit === "function") {
          form.requestSubmit();
        } else {
          form.submit();
        }
        return;
      }

      // Default ("form"): gather metadata + staged image and pre-fill the clean manual form
      this.barcodeError = false;
      this.barcodeStatus = window.beakerT("capture.analyzing_status") || "Looking up...";
      try {
        const url = `/api/v1/lookup/${encodeURIComponent(provider)}?q=${encodeURIComponent(code)}&domain=${encodeURIComponent(this.captureDomain)}&stage_image=true`;
        const resp = await fetch(url, { headers: { Accept: "application/json" } });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || !data.found) {
          this.barcodeError = true;
          this.barcodeStatus = data.error || window.beakerT("capture.lookup_not_found");
          return;
        }

        const form = document.getElementById("capture-manual-form");
        if (form) {
          const nameEl = document.getElementById("manual-item-name");
          if (nameEl) {
            nameEl.value = data.name || code;
            nameEl.dispatchEvent(new Event("input", { bubbles: true }));
          }
          const catEl = document.getElementById("manual-item-category");
          if (catEl) {
            if (Array.isArray(data.category_path) && data.category_path.length > 0) {
              catEl.value = data.category_path.join(" > ");
            } else if (data.category_slug) {
              catEl.value = String(data.category_slug).split(".").pop() || "";
            }
          }
          const qtyEl = document.getElementById("manual-item-qty");
          if (qtyEl && data.detected_quantity) {
            qtyEl.value = String(data.detected_quantity);
          }
          this.manualCategorySlug = data.category_slug || "";
          this.manualDescription = data.description || "";
          this.manualUnit = data.suggested_unit || "pcs";

          const attrs = (data.attributes && typeof data.attributes === "object") ? { ...data.attributes } : {};
          if (this.currentBarcodeTarget && !attrs[this.currentBarcodeTarget]) {
            attrs[this.currentBarcodeTarget] = data.query || code;
          }
          for (const [k, v] of Object.entries(attrs)) {
            if (v === null || v === undefined) continue;
            const inputs = form.querySelectorAll(`[name="attr_${CSS.escape(k)}"]`);
            inputs.forEach((input) => {
              if (input.disabled) return;
              input.value = String(v);
              input.dispatchEvent(new Event("input", { bubbles: true }));
              input.dispatchEvent(new Event("change", { bubbles: true }));
            });
          }
        }

        if (data.staged_image_url) {
          this.revokeManualObjectUrl();
          this.manualStagedImageUrl = data.staged_image_url;
          this.manualPreviewUrl = data.staged_image_url;
          this.manualPreviewLabel = data.name || code;
        }

        this.barcodeError = false;
        this.barcodeStatus = "";
        this.setInputMode("manual");
      } catch (_err) {
        this.barcodeError = true;
        this.barcodeStatus = window.beakerT("capture.lookup_not_found");
      }
    },

    applyBarcodeToTarget() {
      const code = String(this.barcodeCode || "").trim();
      const target = this.currentBarcodeTarget;
      if (!code || !target) return;
      const form = document.getElementById("capture-manual-form");
      if (form) {
        const input = form.querySelector(`[name="attr_${CSS.escape(target)}"]`);
        if (input) {
          input.value = code;
          input.dispatchEvent(new Event("input", { bubbles: true }));
          input.dispatchEvent(new Event("change", { bubbles: true }));
        }
      }
      this.barcodeError = false;
      this.barcodeStatus = window.beakerT("capture.barcode_applied", { code, target });
      this.setInputMode("manual");
      this.$nextTick(() => {
        const nameEl = document.getElementById("manual-item-name");
        if (nameEl && !nameEl.value) nameEl.focus();
      });
    },

    submitBarcodeToAi() {
      const code = String(this.barcodeCode || "").trim();
      if (!code) return;
      const form = document.getElementById("capture-analyze-form");
      const promptEl = document.getElementById("capture-prompt-input");
      if (!form || !promptEl) return;
      promptEl.value = code;
      if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else {
        form.submit();
      }
    },

    onDropFile(event) {
      this.dragOver = false;
      const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
      if (!file) return;
      if (this.$refs.uploadInput && typeof DataTransfer !== "undefined") {
        try {
          this._lastDropFile = file;
          this._lastDropAt = Date.now();
          const dt = new DataTransfer();
          dt.items.add(file);
          this.$refs.uploadInput.files = dt.files;
          this.processSelectedUploadFile(file);
          return;
        } catch (_err) {
          this._lastDropFile = null;
        }
      }
      const reader = new FileReader();
      reader.onload = () => {
        const dataUrl = typeof reader.result === "string" ? reader.result : "";
        if (!dataUrl) return;
        if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
        if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
        this.revokeObjectUrl();
        this.webcamDataUrl = dataUrl;
        this.previewUrl = dataUrl;
        const kb = Math.max(1, Math.round(file.size / 1024));
        this.previewLabel = `${file.name} (${kb} KB)`;
        this.webcamError = "";
        this.handlePhotoAcquired(dataUrl, { file });
      };
      reader.readAsDataURL(file);
    },

    async ensureResistorScanner() {
      if (
        window.BeakerResistorScanner &&
        typeof window.BeakerResistorScanner.preScanImageElement === "function"
      ) {
        return window.BeakerResistorScanner;
      }
      if (typeof document === "undefined" || typeof document.createElement !== "function") {
        return null;
      }
      await new Promise((resolve) => {
        const existing = document.querySelector('script[src*="/static/js/resistor_scanner.js"]');
        if (existing && !window.BeakerResistorScanner) {
          const onDone = () => resolve();
          existing.addEventListener("load", onDone, { once: true });
          existing.addEventListener("error", onDone, { once: true });
          setTimeout(onDone, 1200);
          return;
        }
        const script = document.createElement("script");
        script.src = "/static/js/resistor_scanner.js?v=37";
        script.onload = () => resolve();
        script.onerror = () => resolve();
        (document.head || document.documentElement).appendChild(script);
      });
      return window.BeakerResistorScanner &&
        typeof window.BeakerResistorScanner.preScanImageElement === "function"
        ? window.BeakerResistorScanner
        : null;
    },

    async decodeImageElementFromUrl(srcUrl) {
      if (!srcUrl || typeof Image === "undefined") return null;
      const img = new Image();
      img.decoding = "async";
      await new Promise((resolve, reject) => {
        let settled = false;
        const doneOk = () => {
          if (settled) return;
          settled = true;
          resolve();
        };
        const doneErr = (err) => {
          if (settled) return;
          settled = true;
          reject(err || new Error("Image failed to load"));
        };
        img.onload = () => doneOk();
        img.onerror = (e) => doneErr(e);
        img.src = srcUrl;
        if (img.complete && img.naturalWidth > 0 && img.naturalHeight > 0) {
          doneOk();
        }
      });
      if (typeof img.decode === "function") {
        try {
          await img.decode();
        } catch (decodeErr) {
          if (!(img.naturalWidth > 0 && img.naturalHeight > 0)) {
            throw decodeErr;
          }
        }
      }
      const hasNaturalDims =
        typeof img.naturalWidth === "number" || typeof img.decode === "function";
      if (hasNaturalDims && !(img.naturalWidth > 0 && img.naturalHeight > 0)) {
        throw new Error("Decoded image has naturalWidth=0");
      }
      return img;
    },

    readFileAsDataUrl(file) {
      return new Promise((resolve, reject) => {
        if (!file || typeof FileReader === "undefined") {
          reject(new Error("FileReader unavailable"));
          return;
        }
        const reader = new FileReader();
        reader.onload = () =>
          resolve(typeof reader.result === "string" ? reader.result : "");
        reader.onerror = (err) => reject(err || new Error("FileReader failed"));
        reader.readAsDataURL(file);
      });
    },

    async runClientPreScan(url, options = {}) {
      const seq = options && typeof options.seq === "number" ? options.seq : this.preScanSeq;
      const isCurrent = () => seq === this.preScanSeq;
      if (isCurrent()) {
        this.preScanResistors = [];
        this.preScanJson = "";
        this.preScanOnlyFlag = "";
      }
      if (this.captureDomain !== "electronics") {
        return [];
      }

      const scanner = await this.ensureResistorScanner();
      if (!scanner || (!url && !(options && options.file) && !(options && options.decodedSource))) {
        return [];
      }

      let timeoutId = null;
      const scanTask = (async () => {
        let bitmapToClose = null;
        try {
          let sourceToScan = null;

          // 1. Primary path: load Image, await complete img.decode(), and require naturalWidth > 0
          if (url) {
            try {
              const decodedImg = await this.decodeImageElementFromUrl(url);
              const validDims =
                typeof decodedImg?.naturalWidth === "number"
                  ? decodedImg.naturalWidth > 0 && decodedImg.naturalHeight > 0
                  : Boolean(decodedImg);
              if (
                decodedImg &&
                validDims &&
                (typeof scanner.hasDecodedCanvasPixels !== "function" ||
                  scanner.hasDecodedCanvasPixels(decodedImg))
              ) {
                sourceToScan = decodedImg;
              }
            } catch (_imgErr) {
              sourceToScan = null;
            }
          }

          // 2. Fallback A: direct pre-decoded canvas (e.g. live webcam snapshot)
          if (
            !sourceToScan &&
            options &&
            options.decodedSource &&
            options.decodedSource.width > 0 &&
            options.decodedSource.height > 0
          ) {
            sourceToScan = options.decodedSource;
          }

          // 3. Fallback B: createImageBitmap(file) bypasses WebKit detached blob: URL lazy decoding
          if (
            !sourceToScan &&
            options &&
            options.file &&
            typeof createImageBitmap === "function"
          ) {
            try {
              const bmp = await createImageBitmap(options.file);
              if (bmp && bmp.width > 0 && bmp.height > 0) {
                bitmapToClose = bmp;
                sourceToScan = bmp;
              }
            } catch (_bmpErr) {}
          }

          // 4. Fallback C: FileReader data URL + await img.decode() (naturalWidth > 0)
          if (!sourceToScan && options && options.file) {
            try {
              const dataUrl = await this.readFileAsDataUrl(options.file);
              if (dataUrl) {
                const dataImg = await this.decodeImageElementFromUrl(dataUrl);
                if (dataImg && dataImg.naturalWidth > 0 && dataImg.naturalHeight > 0) {
                  sourceToScan = dataImg;
                }
              }
            } catch (_frErr) {}
          }

          if (!sourceToScan) {
            return [];
          }

          const found = scanner.preScanImageElement(sourceToScan);
          if (Array.isArray(found) && found.length > 0 && isCurrent()) {
            this.preScanResistors = found;
            this.preScanJson = JSON.stringify(found);
            this.preScanOnlyFlag = "true";
            return found;
          }
          return [];
        } catch (err) {
          if (typeof console !== "undefined" && typeof console.warn === "function") {
            console.warn("[beaker] client-resistor-prescan failed:", err);
          }
          if (isCurrent()) {
            this.preScanResistors = [];
            this.preScanJson = "";
            this.preScanOnlyFlag = "";
          }
          return [];
        } finally {
          if (bitmapToClose && typeof bitmapToClose.close === "function") {
            try {
              bitmapToClose.close();
            } catch (_closeErr) {}
          }
        }
      })();

      this.preScanInFlight = scanTask;
      try {
        const result = await Promise.race([
          scanTask,
          new Promise((resolve) => {
            timeoutId = setTimeout(() => resolve([]), 8000);
          }),
        ]);
        return Array.isArray(result) ? result : [];
      } finally {
        if (timeoutId) clearTimeout(timeoutId);
        if (this.preScanInFlight === scanTask) {
          this.preScanInFlight = null;
        }
      }
    },

    submitCaptureForm(overrides = null) {
      const form =
        (this.$el && this.$el.querySelector("#capture-analyze-form")) ||
        document.getElementById("capture-analyze-form");
      if (!form) {
        this.photoSubmitting = false;
        return;
      }
      const effPreScanJson =
        overrides && typeof overrides.preScanJson === "string"
          ? overrides.preScanJson
          : this.preScanJson;
      const effPreScanOnly =
        overrides && typeof overrides.preScanOnlyFlag === "string"
          ? overrides.preScanOnlyFlag
          : this.preScanOnlyFlag;
      if (effPreScanJson) {
        this.preScanJson = effPreScanJson;
        this.preScanOnlyFlag = effPreScanOnly || "true";
      }

      const syncHidden = (name, val) => {
        const el = form.querySelector(`input[name="${name}"]`);
        if (el) {
          el.value = val;
          if (typeof el.setAttribute === "function") {
            el.setAttribute("value", val);
          }
        }
      };
      syncHidden("webcam_image_base64", this.inputMode === "photo" ? this.webcamDataUrl : "");
      syncHidden("prescan_resistors_json", this.inputMode === "photo" ? effPreScanJson : "");
      syncHidden("prescan_only", this.inputMode === "photo" ? effPreScanOnly : "");
      syncHidden(
        "auto_llm_on_empty",
        this.inputMode === "photo" ? (this.autoLlmOnEmpty ? "true" : "false") : ""
      );

      this.onCaptureFormSubmit();

      const isHtmxForm =
        typeof form.hasAttribute === "function" ? form.hasAttribute("hx-post") : true;
      if (isHtmxForm && window.htmx && typeof window.htmx.trigger === "function") {
        window.htmx.trigger(form, "submit");
      } else if (typeof form.requestSubmit === "function") {
        form.requestSubmit();
      } else if (typeof form.submit === "function") {
        form.submit();
      }
    },

    async onAutoLlmToggleChange() {
      try {
        await fetch("/items/capture/settings/auto-llm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: Boolean(this.autoLlmOnEmpty) }),
        });
      } catch (_err) {}
    },

    async handlePhotoAcquired(url, options = {}) {
      const seq = ++this.preScanSeq;
      if (!this.autoSubmitPhoto) {
        await this.runClientPreScan(url, { ...options, seq });
        return;
      }
      this.photoSubmitting = true;
      const found = await this.runClientPreScan(url, { ...options, seq });
      if (seq !== this.preScanSeq) {
        return;
      }
      const preScanJson = Array.isArray(found) && found.length > 0 ? JSON.stringify(found) : "";
      const preScanOnlyFlag = preScanJson ? "true" : "";
      this.$nextTick(() => {
        if (seq !== this.preScanSeq) return;
        this.submitCaptureForm({ preScanJson, preScanOnlyFlag });
      });
    },

    onPromptKeydown(event) {
      if (
        !event ||
        event.isComposing ||
        event.shiftKey ||
        event.ctrlKey ||
        event.metaKey ||
        event.altKey
      ) {
        return;
      }
      if (this.inputMode === "text") {
        event.preventDefault();
        const val = event.target && typeof event.target.value === "string" ? event.target.value : "";
        if (!val.trim() || this.aiJobRunning) return;
        this.submitCaptureForm();
      } else if (this.inputMode === "photo") {
        event.preventDefault();
      }
    },

    preScanBadgeLabel() {
      if (!this.preScanResistors.length) return "";
      const totalParts = this.preScanResistors.reduce(
        (sum, g) =>
          sum + Math.max(1, Number(g.quantity) || (Array.isArray(g.boxes) ? g.boxes.length : 1)),
        0
      );
      return window.beakerT("capture.prescan_resistors_badge", {
        count: totalParts,
        sample: this.preScanResistors[0]?.value || "",
      });
    },

    openPreScanInInspector() {
      if (!this.preScanResistors.length) return;
      this.preScanOnlyFlag = "true";
      this.$nextTick(() => {
        this.submitCaptureForm();
      });
    },

    revokeObjectUrl() {
      if (this.objectUrl) {
        try {
          URL.revokeObjectURL(this.objectUrl);
        } catch (_err) {}
        this.objectUrl = null;
      }
    },

    onCameraFile(event) {
      const file = event && event.target && event.target.files && event.target.files[0];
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
      this.handlePhotoAcquired(this.previewUrl, { file });
    },

    processSelectedUploadFile(file) {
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
      this.handlePhotoAcquired(this.previewUrl, { file });
    },

    onUploadFile(event) {
      const file = event && event.target && event.target.files && event.target.files[0];
      if (!file) return;
      if (this._lastDropFile === file && Date.now() - this._lastDropAt < 250) {
        this._lastDropFile = null;
        return;
      }
      this.processSelectedUploadFile(file);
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
            width: { ideal: 2560 },
            height: { ideal: 1920 },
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
      const maxEdge = 2560;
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
      const dataUrl = canvas.toDataURL("image/jpeg", 0.92);

      if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
      if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
      this.revokeObjectUrl();
      this.webcamDataUrl = dataUrl;
      this.previewUrl = dataUrl;
      this.previewLabel = `Webcam ${w}×${h} px JPEG`;
      this.stopWebcam();
      this.handlePhotoAcquired(dataUrl, { decodedSource: canvas });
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
      this.preScanSeq += 1;
      this.stopWebcam();
      this.revokeObjectUrl();
      this.previewUrl = "";
      this.previewLabel = "";
      this.webcamDataUrl = "";
      this.preScanResistors = [];
      this.preScanJson = "";
      this.preScanOnlyFlag = "";
      this.photoSubmitting = false;
      if (this.$refs.cameraInput) this.$refs.cameraInput.value = "";
      if (this.$refs.uploadInput) this.$refs.uploadInput.value = "";
    },

    revokeManualObjectUrl() {
      if (this.manualObjectUrl) {
        try {
          URL.revokeObjectURL(this.manualObjectUrl);
        } catch (_err) {}
        this.manualObjectUrl = null;
      }
    },

    onManualPhotoChange(event) {
      const file = event.target.files && event.target.files[0];
      if (!file) return;
      this.revokeManualObjectUrl();
      this.manualObjectUrl = URL.createObjectURL(file);
      this.manualPreviewUrl = this.manualObjectUrl;
      const kb = Math.max(1, Math.round(file.size / 1024));
      this.manualPreviewLabel = `${file.name} (${kb} KB)`;
    },

    clearManualPhoto() {
      this.revokeManualObjectUrl();
      this.manualStagedImageUrl = "";
      this.manualPreviewUrl = "";
      this.manualPreviewLabel = "";
      if (this.$refs.manualPhotoInput) {
        this.$refs.manualPhotoInput.value = "";
      }
    },

    async onManualFootprintInput(rawVal) {
      const q = (rawVal || "").trim();
      this.manualFootprint = rawVal || "";
      if (!q) {
        this.manualFpImg = "";
        this.manualFpLib = "";
        this.manualFpOptions = [];
        return;
      }
      try {
        const [resResp, searchResp] = await Promise.all([
          fetch(`/api/footprints/resolve?id=${encodeURIComponent(q)}`),
          q.length >= 2
            ? fetch(`/api/footprints/search?q=${encodeURIComponent(q)}&limit=25`)
            : Promise.resolve(null),
        ]);
        if (resResp && resResp.ok) {
          const resData = await resResp.json();
          if (resData && resData.found && resData.footprint) {
            this.manualFpImg = resData.footprint.image_url || "";
            this.manualFpLib = resData.footprint.library || "";
          } else {
            this.manualFpImg = "";
            this.manualFpLib = "";
          }
        }
        if (searchResp && searchResp.ok) {
          const sData = await searchResp.json();
          this.manualFpOptions = Array.isArray(sData.footprints) ? sData.footprints : [];
        }
      } catch (_err) {}
    },

    destroy() {
      this.stopWebcam();
      this.revokeObjectUrl();
      this.revokeManualObjectUrl();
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
    verifySsl: true,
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
          this.verifySsl = parsed.verifySsl !== undefined ? Boolean(parsed.verifySsl) : true;
        }
      } catch (_err) {}
    },

    onProviderChange() {
      const prof = this.profiles[this.provider] || {};
      const restoredModel = prof.model || "";
      this.baseUrl = prof.base_url || this.baseUrl || "http://localhost:1234/v1";
      this.apiKey = prof.masked_api_key || "";
      this.hasSecretKey = Boolean(prof.has_secret_key);
      this.clearApiKey = false;
      this.modelsSource = "";
      this.modelsMessage = "";
      const presetModels = Array.isArray(prof.initial_models) ? prof.initial_models.slice() : [];
      if (restoredModel && !presetModels.includes(restoredModel)) {
        presetModels.unshift(restoredModel);
      }
      this.models = presetModels.length ? presetModels : restoredModel ? [restoredModel] : [];
      this.selectedModel = restoredModel || (this.models[0] || "");
    },

    async fetchModels(preserveCurrentSelection = false) {
      const seq = ++this.reqCounter;
      this.loadingModels = true;
      try {
        const body = {
          provider: this.provider,
          base_url: this.baseUrl,
          api_key: this.apiKey,
          verify_ssl: Boolean(this.verifySsl),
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
  // Accessible Reactive 2-Column Admin Settings Controller + Theme Studio Drawer
  // -----------------------------------------------------------------------
  Alpine.data("adminUsersModal", (initialOpen = false, initialEditUserId = null) => ({
    createUserOpen: Boolean(initialOpen),
    editingUserId: initialEditUserId ? Number(initialEditUserId) : null,
    showPw: false,

    openCreateUserModal() {
      this.createUserOpen = true;
      this.$nextTick(() => {
        if (this.$refs.newUserUsername) this.$refs.newUserUsername.focus();
      });
    },

    closeCreateUserModal() {
      this.createUserOpen = false;
      if (this.$refs.userModalBackdrop) {
        this.$refs.userModalBackdrop.style.display = "none";
      }
    },

    toggleEditUser(userId) {
      const uid = Number(userId);
      if (this.editingUserId === uid) {
        this.closeEditUser(uid);
        return;
      }
      this.editingUserId = uid;
      this.$nextTick(() => {
        const sel = document.getElementById(`user-role-${uid}`);
        if (sel) sel.focus();
      });
    },

    closeEditUser(userId) {
      const uid = Number(userId);
      const form = document.getElementById(`admin-user-edit-form-${uid}`);
      if (form && typeof form.reset === "function") {
        form.reset();
      }
      if (this.editingUserId === uid) {
        this.editingUserId = null;
      }
    },
  }));

  Alpine.data("adminRolesModal", (initialOpen = false, initialOpenRoleId = null) => ({
    createRoleOpen: Boolean(initialOpen),
    openRoles: initialOpenRoleId ? { [Number(initialOpenRoleId)]: true } : {},

    openCreateRoleModal() {
      this.createRoleOpen = true;
      this.$nextTick(() => {
        if (this.$refs.newRoleName) this.$refs.newRoleName.focus();
      });
    },

    closeCreateRoleModal() {
      this.createRoleOpen = false;
      if (this.$refs.roleModalBackdrop) {
        this.$refs.roleModalBackdrop.style.display = "none";
      }
    },

    isRoleOpen(roleId) {
      return Boolean(this.openRoles[Number(roleId)]);
    },

    toggleRole(roleId) {
      const rid = Number(roleId);
      this.openRoles = { ...this.openRoles, [rid]: !this.openRoles[rid] };
    },
  }));

  const ADMIN_TAB_ALIASES = {
    general: "kiosk",
    appearance: "themes",
    ai: "llm",
    catalogs: "categories",
    data: "backup",
    "pick-by-light": "hardware",
    "export-queue": "partlens",
    dataset: "partlens",
    rbac: "users",
    roles: "users",
    permissions: "users",
    module: "plugins",
    modules: "plugins",
    "domain-plugins": "plugins",
  };

  Alpine.data(
    "adminTabs",
    (
      initialTab = "kiosk",
      allowedTabs = [],
      initialUsersSubTab = "users",
      allowedUsersSubTabs = ["users", "roles"]
    ) => ({
      activeTab: initialTab,
      usersSubTab: initialUsersSubTab,
      themeStudioOpen: false,
      allowed:
        Array.isArray(allowedTabs) && allowedTabs.length
          ? allowedTabs
          : ["kiosk", "themes", "llm", "categories", "backup"],
      allowedUsersSub:
        Array.isArray(allowedUsersSubTabs) && allowedUsersSubTabs.length
          ? allowedUsersSubTabs
          : ["users", "roles"],

      init() {
        if (!this.allowedUsersSub.includes(this.usersSubTab)) {
          this.usersSubTab = this.allowedUsersSub[0] || "users";
        }
        this.syncFromUrl();
        window.addEventListener("popstate", () => this.syncFromUrl());
        window.addEventListener("hashchange", () => this.syncFromUrl());
      },

      normalizeTabKey(raw) {
        const clean = String(raw || "").trim().toLowerCase();
        return ADMIN_TAB_ALIASES[clean] || clean;
      },

      syncFromUrl() {
        try {
          const url = new URL(window.location.href);
          const hashRaw = (url.hash || "").replace(/^#(?:tab=)?/, "").trim();
          const queryRaw = (url.searchParams.get("tab") || "").trim();
          const subRaw = (url.searchParams.get("sub") || "").trim().toLowerCase();
          if (hashRaw === "theme-studio" || url.searchParams.get("studio") === "1") {
            if (this.allowed.includes("themes")) {
              this.activeTab = "themes";
              this.themeStudioOpen = true;
              return;
            }
          }
          const rawKey = (queryRaw || hashRaw).toLowerCase();
          const candidate = this.normalizeTabKey(rawKey);
          if (candidate && this.allowed.includes(candidate)) {
            this.activeTab = candidate;
          }
          if (this.activeTab === "users") {
            let desiredSub = subRaw;
            if (!desiredSub && ["roles", "rbac", "permissions"].includes(rawKey)) {
              desiredSub = "roles";
            }
            if (desiredSub && this.allowedUsersSub.includes(desiredSub)) {
              this.usersSubTab = desiredSub;
            } else if (!this.allowedUsersSub.includes(this.usersSubTab)) {
              this.usersSubTab = this.allowedUsersSub[0] || "users";
            }
          }
        } catch (_err) {}
      },

      selectTab(tabKey, focusTab = false) {
        const rawKey = String(tabKey || "").trim().toLowerCase();
        const resolved = this.normalizeTabKey(rawKey);
        if (!this.allowed.includes(resolved)) return;
        this.activeTab = resolved;
        if (resolved === "users" && ["roles", "rbac", "permissions"].includes(rawKey)) {
          if (this.allowedUsersSub.includes("roles")) {
            this.usersSubTab = "roles";
          }
        }
        if (resolved !== "themes") {
          this.themeStudioOpen = false;
        }
        try {
          const url = new URL(window.location.href);
          url.searchParams.set("tab", resolved);
          if (resolved === "users" && this.usersSubTab === "roles" && this.allowedUsersSub.includes("users")) {
            url.searchParams.set("sub", "roles");
          } else {
            url.searchParams.delete("sub");
          }
          url.searchParams.delete("studio");
          url.searchParams.delete("saved");
          url.searchParams.delete("error");
          url.searchParams.delete("merged");
          url.searchParams.delete("backup_created");
          url.searchParams.delete("imported");
          url.searchParams.delete("skipped");
          url.searchParams.delete("create_modal");
          url.hash = "";
          window.history.replaceState({ tab: resolved, sub: this.usersSubTab }, "", url.toString());
        } catch (_err) {}

        this.$nextTick(() => {
          const btn = this.$el.querySelector(`[role="tab"][data-tab-key="${resolved}"]`);
          if (btn) {
            btn.scrollIntoView({ block: "nearest", inline: "nearest" });
            if (focusTab) btn.focus();
          }
        });
      },

      selectUsersSubTab(subKey, focusSubTab = false) {
        const clean = String(subKey || "").trim().toLowerCase();
        if (!this.allowedUsersSub.includes(clean)) return;
        this.activeTab = "users";
        this.usersSubTab = clean;
        try {
          const url = new URL(window.location.href);
          url.searchParams.set("tab", "users");
          if (clean && clean !== "users") {
            url.searchParams.set("sub", clean);
          } else {
            url.searchParams.delete("sub");
          }
          url.searchParams.delete("saved");
          url.searchParams.delete("error");
          url.searchParams.delete("create_modal");
          url.hash = "";
          window.history.replaceState({ tab: "users", sub: clean }, "", url.toString());
        } catch (_err) {}

        if (focusSubTab) {
          this.$nextTick(() => {
            const btn = this.$el.querySelector(`[role="tab"][data-subtab-key="${clean}"]`);
            if (btn) btn.focus();
          });
        }
      },

      onUsersSubTabKeydown(event) {
        const subtabs = Array.from(
          event.currentTarget.querySelectorAll('[role="tab"][data-subtab-key]')
        );
        if (!subtabs.length) return;
        const currentIdx = subtabs.findIndex(
          (b) => b.getAttribute("data-subtab-key") === this.usersSubTab
        );
        let nextIdx = -1;
        if (event.key === "ArrowRight") {
          nextIdx = (currentIdx + 1) % subtabs.length;
        } else if (event.key === "ArrowLeft") {
          nextIdx = (currentIdx - 1 + subtabs.length) % subtabs.length;
        } else if (event.key === "Home") {
          nextIdx = 0;
        } else if (event.key === "End") {
          nextIdx = subtabs.length - 1;
        }
        if (nextIdx >= 0) {
          event.preventDefault();
          const key = subtabs[nextIdx].getAttribute("data-subtab-key");
          if (key) this.selectUsersSubTab(key, true);
        }
      },

    openThemeStudio() {
      if (!this.allowed.includes("themes")) return;
      if (this.activeTab !== "themes") {
        this.selectTab("themes", false);
      }
      this.themeStudioOpen = true;
      this.$nextTick(() => {
        const input = document.getElementById("builder-theme-name");
        if (input) input.focus();
      });
    },

    closeThemeStudio() {
      this.themeStudioOpen = false;
      this.$nextTick(() => {
        const trigger = document.getElementById("open-theme-studio-btn");
        if (trigger) trigger.focus();
      });
    },

    onTabKeydown(event) {
      const tabs = Array.from(this.$el.querySelectorAll('[role="tab"][data-tab-key]'));
      if (!tabs.length) return;
      const currentIdx = tabs.findIndex(
        (b) => b.getAttribute("data-tab-key") === this.activeTab
      );
      let nextIdx = -1;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        nextIdx = (currentIdx + 1) % tabs.length;
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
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

  // -----------------------------------------------------------------------
  // Reusable KiCad / Part-DB Footprint Autocomplete + Live Preview + Catalog
  // Used in Item Detail inline edit and Quick-View Drawer edit forms.
  // -----------------------------------------------------------------------
  Alpine.data("itemFootprintAutocomplete", () => ({
    fpValue: "",
    fpImg: "",
    fpLib: "",
    initVal: "",
    initImg: "",
    initLib: "",
    suggestions: [],
    dropdownOpen: false,
    activeIdx: -1,
    query: "",
    group: "all",
    results: [],
    loading: false,
    _boundForm: null,
    _onFormReset: null,

    init() {
      const ds = this.$el.dataset || {};
      this.initVal = ds.fpValue || "";
      this.initImg = ds.fpImg || "";
      this.initLib = ds.fpLib || "";
      this.fpValue = this.initVal;
      this.fpImg = this.initImg;
      this.fpLib = this.initLib;

      if (this.fpValue && !this.fpImg) {
        this.resolveOnly(this.fpValue);
      }

      const form = this.$el.closest("form");
      if (form) {
        this._boundForm = form;
        this._onFormReset = () => {
          window.setTimeout(() => this.resetState(), 0);
        };
        form.addEventListener("reset", this._onFormReset);
      }
    },

    destroy() {
      if (this._boundForm && this._onFormReset) {
        this._boundForm.removeEventListener("reset", this._onFormReset);
      }
    },

    resetState() {
      this.fpValue = this.initVal;
      this.fpImg = this.initImg;
      this.fpLib = this.initLib;
      this.suggestions = [];
      this.dropdownOpen = false;
      this.activeIdx = -1;
    },

    async resolveOnly(rawVal) {
      const q = String(rawVal || "").trim();
      if (!q) return;
      try {
        const res = await fetch(`/api/footprints/resolve?id=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        const data = await res.json();
        if (data && data.found && data.footprint) {
          this.fpImg = data.footprint.image_url || "";
          this.fpLib = data.footprint.library || "";
        }
      } catch (_err) {}
    },

    async onInput(rawVal) {
      this.fpValue = String(rawVal || "");
      const q = this.fpValue.trim();
      if (!q) {
        this.fpImg = "";
        this.fpLib = "";
        this.suggestions = [];
        this.dropdownOpen = false;
        this.activeIdx = -1;
        return;
      }
      const searchTerm = q.includes(":") ? q.split(":")[1] || q : q;
      try {
        const [resResp, searchResp] = await Promise.all([
          fetch(`/api/footprints/resolve?id=${encodeURIComponent(q)}`),
          fetch(`/api/footprints/search?q=${encodeURIComponent(searchTerm)}&limit=15`),
        ]);
        if (resResp && resResp.ok) {
          const rData = await resResp.json();
          if (rData && rData.found && rData.footprint) {
            this.fpImg = rData.footprint.image_url || "";
            this.fpLib = rData.footprint.library || "";
          } else {
            this.fpImg = "";
            this.fpLib = "";
          }
        }
        if (searchResp && searchResp.ok) {
          const sData = await searchResp.json();
          this.suggestions = Array.isArray(sData.footprints) ? sData.footprints : [];
          this.dropdownOpen = this.suggestions.length > 0;
          this.activeIdx = -1;
        }
      } catch (_err) {}
    },

    async onFocus() {
      if (this.suggestions.length > 0) {
        this.dropdownOpen = true;
        return;
      }
      const q = this.fpValue.trim();
      if (q.length >= 2) {
        const searchTerm = q.includes(":") ? q.split(":")[1] || q : q;
        try {
          const resp = await fetch(
            `/api/footprints/search?q=${encodeURIComponent(searchTerm)}&limit=15`
          );
          if (resp.ok) {
            const data = await resp.json();
            this.suggestions = Array.isArray(data.footprints) ? data.footprints : [];
            this.dropdownOpen = this.suggestions.length > 0;
          }
        } catch (_err) {}
      }
    },

    onKeydown(event) {
      if (!this.dropdownOpen || !this.suggestions.length) {
        if (event.key === "ArrowDown" && this.suggestions.length) {
          this.dropdownOpen = true;
          this.activeIdx = 0;
          event.preventDefault();
        }
        return;
      }
      if (event.key === "ArrowDown") {
        event.preventDefault();
        this.activeIdx = (this.activeIdx + 1) % this.suggestions.length;
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        this.activeIdx =
          (this.activeIdx - 1 + this.suggestions.length) % this.suggestions.length;
      } else if (event.key === "Enter" && this.activeIdx >= 0) {
        event.preventDefault();
        const picked = this.suggestions[this.activeIdx];
        if (picked) this.pickSuggestion(picked);
      } else if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        this.dropdownOpen = false;
      }
    },

    pickSuggestion(fp) {
      if (!fp) return;
      this.fpValue = fp.id || "";
      this.fpImg = fp.image_url || "";
      this.fpLib = fp.library || "";
      this.dropdownOpen = false;
      this.activeIdx = -1;
    },

    async openCatalog() {
      this.dropdownOpen = false;
      const curr = this.fpValue.trim();
      this.query = curr.includes(":") ? curr.split(":")[1] || "" : curr;
      this.group = "all";
      const dlg = this.$refs.fpDialog;
      if (dlg && !dlg.open) {
        dlg.showModal();
      }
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
          this.results = Array.isArray(data.footprints) ? data.footprints : [];
        }
      } catch (_err) {
      } finally {
        this.loading = false;
      }
    },

    selectFootprint(fp) {
      this.pickSuggestion(fp);
      this.closeCatalog();
    },
  }));

  const THEME_STUDIO_FONT_SANS_PRESETS = {
    system_native: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, Helvetica, Arial, sans-serif',
    inter_studio: '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
    geometric_sans: '"Geist", "Avenir Next", "Century Gothic", "Helvetica Neue", sans-serif',
    humanist_sans: '"Gill Sans", "Optima", "Candara", "Segoe UI", "Trebuchet MS", sans-serif',
  };

  const THEME_STUDIO_FONT_MONO_PRESETS = {
    system_mono: 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Monaco, Consolas, monospace',
    jetbrains_mono: '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    ibm_plex_mono: '"IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
  };

  const THEME_STUDIO_STARTER_PRESETS = {
    clean_light: {
      label: "Clean Light",
      base: "light",
      fontSans: "inter_studio",
      fontMono: "jetbrains_mono",
      tokens: {
        bgCanvas: "#fafafa",
        bgSurface: "#ffffff",
        bgSurfaceElevated: "#f4f4f5",
        textHeading: "#09090b",
        textPrimary: "#18181b",
        textMuted: "#71717a",
        borderSubtle: "#e2e8f0",
        borderStrong: "#cbd5e1",
        btnPrimaryBg: "#171717",
        btnPrimaryFg: "#ffffff",
        accentPrimary: "#2563eb",
        statusWarn: "#d97706",
        statusOk: "#10b981",
        footprintBg: "#f8fafc",
        footprintFg: "#0f172a",
      },
    },
    deep_charcoal: {
      label: "Deep Charcoal",
      base: "dark",
      fontSans: "inter_studio",
      fontMono: "jetbrains_mono",
      tokens: {
        bgCanvas: "#141416",
        bgSurface: "#1d1d20",
        bgSurfaceElevated: "#27272a",
        textHeading: "#fafafa",
        textPrimary: "#e4e4e7",
        textMuted: "#a1a1aa",
        borderSubtle: "#2e2e34",
        borderStrong: "#3f3f46",
        btnPrimaryBg: "#e5e5e5",
        btnPrimaryFg: "#141416",
        accentPrimary: "#3b82f6",
        statusWarn: "#d97706",
        statusOk: "#34d399",
        footprintBg: "#f4f4f5",
        footprintFg: "#18181b",
      },
    },
    solarized_lab: {
      label: "Solarized Lab",
      base: "dark",
      fontSans: "geometric_sans",
      fontMono: "ibm_plex_mono",
      tokens: {
        bgCanvas: "#002b36",
        bgSurface: "#073642",
        bgSurfaceElevated: "#0e4756",
        textHeading: "#fdf6e3",
        textPrimary: "#eee8d5",
        textMuted: "#93a1a1",
        borderSubtle: "#195463",
        borderStrong: "#2aa198",
        btnPrimaryBg: "#eee8d5",
        btnPrimaryFg: "#002b36",
        accentPrimary: "#2aa198",
        statusWarn: "#cb4b16",
        statusOk: "#859900",
        footprintBg: "#fdf6e3",
        footprintFg: "#073642",
      },
    },
    phosphor_crt: {
      label: "Phosphor CRT",
      base: "dark",
      fontSans: "geometric_sans",
      fontMono: "ibm_plex_mono",
      tokens: {
        bgCanvas: "#07110b",
        bgSurface: "#0d1c13",
        bgSurfaceElevated: "#142b1d",
        textHeading: "#e6ffec",
        textPrimary: "#a7f3c1",
        textMuted: "#5eb87e",
        borderSubtle: "#1f472e",
        borderStrong: "#2ea057",
        btnPrimaryBg: "#33ff66",
        btnPrimaryFg: "#07110b",
        accentPrimary: "#33ff66",
        statusWarn: "#ffcc00",
        statusOk: "#33ff66",
        footprintBg: "#e6ffec",
        footprintFg: "#07110b",
      },
    },
  };

  const BEAKER_SWATCH_NEUTRALS = [
    "#09090b", "#141416", "#18181b", "#1d1d20", "#27272a", "#2e2e34", "#3f3f46", "#52525b",
    "#71717a", "#a1a1aa", "#cbd5e1", "#e2e8f0", "#e5e5e5", "#f4f4f5", "#fafafa", "#ffffff",
  ];

  const BEAKER_SWATCH_ACCENTS = [
    "#171717", "#0f172a", "#2563eb", "#3b82f6", "#0ea5e9", "#2aa198", "#10b981", "#34d399",
    "#33ff66", "#859900", "#d97706", "#f59e0b", "#cb4b16", "#ef4444", "#002b36", "#fdf6e3",
  ];

  function hexToRgbTuple(hexStr) {
    const clean = String(hexStr || "").trim().replace(/^#/, "");
    if (/^[0-9a-fA-F]{3}$/.test(clean)) {
      return {
        r: parseInt(clean[0] + clean[0], 16),
        g: parseInt(clean[1] + clean[1], 16),
        b: parseInt(clean[2] + clean[2], 16),
      };
    }
    if (/^[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$/.test(clean)) {
      return {
        r: parseInt(clean.slice(0, 2), 16),
        g: parseInt(clean.slice(2, 4), 16),
        b: parseInt(clean.slice(4, 6), 16),
      };
    }
    return { r: 29, g: 29, b: 32 };
  }

  function rgbTupleToHex(r, g, b) {
    const clamp = (n) => Math.max(0, Math.min(255, Math.round(Number(n) || 0)));
    const to2 = (n) => clamp(n).toString(16).padStart(2, "0");
    return `#${to2(r)}${to2(g)}${to2(b)}`;
  }

  Alpine.data("customThemeBuilder", () => ({
    themeName: "Deep Charcoal Studio",
    themeBase: "dark",
    activePreset: "deep_charcoal",
    appLogo: "",
    favicon: "",
    appleTouchIcon: "",
    appLogoPreview: "",
    faviconPreview: "",
    appleTouchIconPreview: "",
    uploadingSlot: "",
    uploadError: "",
    fontSansChoice: "inter_studio",
    fontSansCustom: "",
    fontMonoChoice: "jetbrains_mono",
    tokens: { ...THEME_STUDIO_STARTER_PRESETS.deep_charcoal.tokens },

    // BEAKER Swatch Color Picker Popover state
    swatchNeutrals: BEAKER_SWATCH_NEUTRALS,
    swatchAccents: BEAKER_SWATCH_ACCENTS,
    pickerOpen: false,
    pickerKey: "bgCanvas",
    pickerLabel: "--bg-canvas",
    pickerTop: 120,
    pickerLeft: 420,
    customSlidersOpen: false,
    rgb: { r: 20, g: 20, b: 22 },

    openSwatchPicker(tokenKey, tokenLabel, event) {
      if (this.pickerOpen && this.pickerKey === tokenKey) {
        this.closeSwatchPicker();
        return;
      }
      this.pickerKey = tokenKey;
      this.pickerLabel = tokenLabel;
      this.customSlidersOpen = false;
      this.rgb = hexToRgbTuple(this.tokens[tokenKey]);

      if (event && event.currentTarget && typeof event.currentTarget.getBoundingClientRect === "function") {
        const rect = event.currentTarget.getBoundingClientRect();
        const popW = 260;
        const popEstH = 290;
        const vw = window.innerWidth || 1440;
        const vh = window.innerHeight || 900;
        let left = rect.left;
        if (left + popW + 12 > vw) {
          left = Math.max(12, vw - popW - 12);
        }
        let top = rect.bottom + 6;
        if (top + popEstH > vh - 12) {
          top = Math.max(12, rect.top - popEstH - 6);
        }
        this.pickerLeft = Math.round(left);
        this.pickerTop = Math.round(top);
      }
      this.pickerOpen = true;
    },

    closeSwatchPicker() {
      this.pickerOpen = false;
      this.customSlidersOpen = false;
    },

    currentPickerColor() {
      return this.tokens[this.pickerKey] || "#141416";
    },

    selectSwatch(hex) {
      if (!this.pickerKey) return;
      this.tokens[this.pickerKey] = hex;
      this.rgb = hexToRgbTuple(hex);
      this.closeSwatchPicker();
    },

    onPopoverHexInput(rawVal) {
      if (!this.pickerKey) return;
      let val = String(rawVal || "").trim();
      if (val && !val.startsWith("#") && /^[0-9a-fA-F]{3,8}$/.test(val)) {
        val = `#${val}`;
      }
      this.tokens[this.pickerKey] = val;
      if (/^#[0-9a-fA-F]{3,8}$/.test(val)) {
        this.rgb = hexToRgbTuple(val);
      }
    },

    onRgbSliderChange() {
      if (!this.pickerKey) return;
      this.tokens[this.pickerKey] = rgbTupleToHex(this.rgb.r, this.rgb.g, this.rgb.b);
    },

    defaultBrandingPath(slot) {
      const suffix = this.themeBase === "light" ? "light" : "dark";
      if (slot === "app-logo") return `/static/branding/beaker-logo-${suffix}.svg`;
      if (slot === "apple-touch-icon") return `/static/branding/apple-touch-icon-${suffix}.png`;
      return `/static/branding/favicon-${suffix}.svg`;
    },

    previewAssetUrl(slot) {
      if (slot === "app-logo") return this.appLogoPreview || this.appLogo || this.defaultBrandingPath(slot);
      if (slot === "apple-touch-icon") return this.appleTouchIconPreview || this.appleTouchIcon || this.defaultBrandingPath(slot);
      return this.faviconPreview || this.favicon || this.defaultBrandingPath(slot);
    },

    activeAssetPathLabel(slot) {
      if (slot === "app-logo" && this.appLogo) return this.appLogo;
      if (slot === "apple-touch-icon" && this.appleTouchIcon) return this.appleTouchIcon;
      if (slot === "favicon" && this.favicon) return this.favicon;
      return `${this.defaultBrandingPath(slot)} (default)`;
    },

    clearBrandingAsset(slot) {
      this.uploadError = "";
      if (slot === "app-logo") {
        this.appLogo = "";
        this.appLogoPreview = "";
      } else if (slot === "apple-touch-icon") {
        this.appleTouchIcon = "";
        this.appleTouchIconPreview = "";
      } else if (slot === "favicon") {
        this.favicon = "";
        this.faviconPreview = "";
      }
    },

    async uploadBrandingAsset(slot, event) {
      const input = event && event.target;
      const file = input && input.files && input.files[0];
      if (!file) return;
      this.uploadError = "";
      this.uploadingSlot = slot;
      try {
        const fd = new FormData();
        fd.append("file", file);
        fd.append("slot", slot);
        const resp = await fetch("/api/admin/themes/assets", {
          method: "POST",
          body: fd,
        });
        const payload = await resp.json().catch(() => ({}));
        if (!resp.ok) {
          this.uploadError = payload.detail || "Branding upload failed.";
          return;
        }
        const canonicalPath = payload.path || payload.url || "";
        const previewUrl = payload.preview_url || canonicalPath;
        if (slot === "app-logo") {
          this.appLogo = canonicalPath;
          this.appLogoPreview = previewUrl;
        } else if (slot === "apple-touch-icon") {
          this.appleTouchIcon = canonicalPath;
          this.appleTouchIconPreview = previewUrl;
        } else if (slot === "favicon") {
          this.favicon = canonicalPath;
          this.faviconPreview = previewUrl;
        }
      } catch (_err) {
        this.uploadError = "Network error while uploading branding asset.";
      } finally {
        this.uploadingSlot = "";
        if (input) input.value = "";
      }
    },

    applyStarterPreset(presetKey, updateName = false) {
      const entry =
        THEME_STUDIO_STARTER_PRESETS[presetKey] ||
        THEME_STUDIO_STARTER_PRESETS.deep_charcoal;
      this.activePreset = presetKey in THEME_STUDIO_STARTER_PRESETS ? presetKey : "deep_charcoal";
      this.themeBase = entry.base;
      this.tokens = { ...entry.tokens };
      this.fontSansChoice = entry.fontSans || "inter_studio";
      this.fontMonoChoice = entry.fontMono || "jetbrains_mono";
      if (updateName) {
        this.themeName = `${entry.label} Custom`;
      }
    },

    sanitizeFontStackValue(raw, fallback) {
      const cleaned = String(raw || "")
        .replace(/[\r\n;{}<>\\()@:]+/g, "")
        .replace(/\/\*/g, "")
        .replace(/\*\//g, "")
        .trim();
      return cleaned || fallback;
    },

    resolvedFontSans() {
      if (this.fontSansChoice === "custom") {
        return this.sanitizeFontStackValue(
          this.fontSansCustom,
          THEME_STUDIO_FONT_SANS_PRESETS.inter_studio
        );
      }
      return (
        THEME_STUDIO_FONT_SANS_PRESETS[this.fontSansChoice] ||
        THEME_STUDIO_FONT_SANS_PRESETS.inter_studio
      );
    },

    resolvedFontMono() {
      return (
        THEME_STUDIO_FONT_MONO_PRESETS[this.fontMonoChoice] ||
        THEME_STUDIO_FONT_MONO_PRESETS.jetbrains_mono
      );
    },

    applyPreset(baseMode) {
      const norm = String(baseMode || "dark").toLowerCase() === "light" ? "clean_light" : "deep_charcoal";
      this.applyStarterPreset(norm, false);
    },

    slugify(raw) {
      let s = String(raw || "custom-theme")
        .trim()
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .replace(/^[-_]+|[-_]+$/g, "");
      if (!s) s = "custom-theme";
      if (s === "system" || s === "light" || s === "dark") s = `custom-${s}`;
      return s;
    },

    sanitizeHeaderValue(val) {
      return String(val || "")
        .replace(/[\r\n]+/g, " ")
        .replace(/\*\//g, "")
        .replace(/\/\*/g, "")
        .trim();
    },

    buildCssText() {
      const name = this.sanitizeHeaderValue(this.themeName) || "Custom Theme";
      const base = this.themeBase === "light" ? "light" : "dark";
      const logo = this.sanitizeHeaderValue(this.appLogo);
      const fav = this.sanitizeHeaderValue(this.favicon);
      const touch = this.sanitizeHeaderValue(this.appleTouchIcon);
      const tk = this.tokens;

      const lines = [
        "/*",
        ` * @theme-name: ${name}`,
        ` * @base: ${base}`,
      ];
      if (logo) lines.push(` * @app-logo: ${logo}`);
      if (fav) lines.push(` * @favicon: ${fav}`);
      if (touch) lines.push(` * @apple-touch-icon: ${touch}`);
      lines.push(
        " */",
        "",
        ":root {",
        "  /* Surfaces & Typography */",
        `  --bg-canvas: ${tk.bgCanvas};`,
        `  --bg-surface: ${tk.bgSurface};`,
        `  --bg-surface-elevated: ${tk.bgSurfaceElevated};`,
        "  --bg-surface-hover: var(--bg-surface-elevated);",
        "  --bg-input: var(--bg-canvas);",
        `  --text-heading: ${tk.textHeading};`,
        `  --text-primary: ${tk.textPrimary};`,
        `  --text-muted: ${tk.textMuted};`,
        "",
        "  /* Hairline Borders */",
        `  --border-subtle: ${tk.borderSubtle};`,
        "  --border-default: var(--border-subtle);",
        `  --border-strong: ${tk.borderStrong};`,
        "",
        "  /* Primary Button, Accent & Status */",
        `  --btn-primary-bg: ${tk.btnPrimaryBg};`,
        `  --btn-primary-fg: ${tk.btnPrimaryFg};`,
        `  --btn-primary-hover: ${tk.btnPrimaryBg};`,
        `  --accent-primary: ${tk.accentPrimary};`,
        `  --amber: ${tk.statusWarn};`,
        `  --emerald: ${tk.statusOk};`,
        `  --accent: ${tk.statusOk};`,
        "",
        "  /* Footprint & Package Symbols (TO-92, DIP-14, DIP-8, SMD) */",
        `  --footprint-bg: ${tk.footprintBg};`,
        `  --footprint-fg: ${tk.footprintFg};`,
        "  --footprint-border: var(--border-subtle);",
        "  --footprint-badge-bg: var(--footprint-bg);",
        "  --footprint-badge-fg: var(--footprint-fg);",
        "  --footprint-badge-border: var(--footprint-border);",
        "",
        "  /* Typography & Fonts (Offline-First Local Stacks) */",
        `  --font-sans: ${this.resolvedFontSans()};`,
        `  --font-mono: ${this.resolvedFontMono()};`,
        "}",
        ""
      );
      return lines.join("\n");
    },

    downloadCss() {
      const css = this.buildCssText();
      const filename = `${this.slugify(this.themeName)}.css`;
      const blob = new Blob([css], { type: "text/css;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
  }));

  // -----------------------------------------------------------------------
  // Workbench Tools Tier-1 Zero-Code CSV Lookup Table Filter (SPEC.md 8)
  // -----------------------------------------------------------------------
  Alpine.data("workbenchLookupTable", (initialRows = []) => ({
    query: "",
    rows: Array.isArray(initialRows) ? initialRows : [],
    get filteredRows() {
      const q = (this.query || "").trim().toLowerCase();
      if (!q) return this.rows;
      return this.rows.filter((row) =>
        Array.isArray(row) && row.some((cell) => String(cell || "").toLowerCase().includes(q))
      );
    },
  }));

  // -----------------------------------------------------------------------
  // Phase 2 (#13): Interactive Collection Tray Bounding-Box Stage
  // -----------------------------------------------------------------------
  Alpine.data("collectionTrayStage", (locationId, initialAnnotations = [], canManage = false) => ({
    locationId,
    annotations: Array.isArray(initialAnnotations) ? initialAnnotations : [],
    canManage: Boolean(canManage),
    drawMode: false,
    dragging: false,
    startPt: null,
    draftBox: null,
    hoveredId: null,
    selectedItemId: "",
    customLabel: "",
    saving: false,
    errorMsg: "",

    toggleDrawMode() {
      this.drawMode = !this.drawMode;
      this.dragging = false;
      this.draftBox = null;
      this.errorMsg = "";
    },

    setHovered(ann) {
      this.hoveredId = ann ? ann.id : null;
      if (ann && ann.item_id) {
        const row = document.getElementById(`loc-stock-row-${ann.item_id}`);
        if (row) row.classList.add("is-tray-highlighted");
      }
    },

    clearHovered() {
      this.hoveredId = null;
      document
        .querySelectorAll(".loc-stock-card-row.is-tray-highlighted")
        .forEach((el) => el.classList.remove("is-tray-highlighted"));
    },

    _normPoint(evt) {
      const vp = this.$refs.viewport;
      if (!vp) return { x: 0, y: 0 };
      const rect = vp.getBoundingClientRect();
      const x = Math.max(0, Math.min(1, (evt.clientX - rect.left) / Math.max(1, rect.width)));
      const y = Math.max(0, Math.min(1, (evt.clientY - rect.top) / Math.max(1, rect.height)));
      return { x, y };
    },

    onPointerDown(evt) {
      if (!this.drawMode || !this.canManage) return;
      if (evt.target && evt.target.closest("button")) return;
      evt.preventDefault();
      const pt = this._normPoint(evt);
      this.dragging = true;
      this.startPt = pt;
      this.draftBox = { x: pt.x, y: pt.y, w: 0.01, h: 0.01 };
    },

    onPointerMove(evt) {
      if (!this.dragging || !this.startPt) return;
      const pt = this._normPoint(evt);
      const x0 = Math.min(this.startPt.x, pt.x);
      const y0 = Math.min(this.startPt.y, pt.y);
      const w = Math.max(0.015, Math.abs(pt.x - this.startPt.x));
      const h = Math.max(0.015, Math.abs(pt.y - this.startPt.y));
      this.draftBox = { x: x0, y: y0, w, h };
    },

    onPointerUp() {
      if (!this.dragging) return;
      this.dragging = false;
      if (this.draftBox && (this.draftBox.w < 0.02 || this.draftBox.h < 0.02)) {
        this.draftBox = null;
      }
    },

    async saveAnnotation() {
      if (!this.draftBox || !this.selectedItemId) return;
      this.saving = true;
      this.errorMsg = "";
      try {
        const resp = await fetch(`/api/locations/${encodeURIComponent(this.locationId)}/annotations`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            x: this.draftBox.x,
            y: this.draftBox.y,
            w: this.draftBox.w,
            h: this.draftBox.h,
            item_id: Number(this.selectedItemId),
            label: (this.customLabel || "").trim() || null,
          }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
          this.errorMsg = data.detail || "Could not save annotation.";
          return;
        }
        this.annotations = Array.isArray(data.collection_annotations)
          ? data.collection_annotations
          : [...this.annotations, data.annotation];
        this.draftBox = null;
        this.customLabel = "";
      } catch (err) {
        this.errorMsg = String(err.message || err);
      } finally {
        this.saving = false;
      }
    },

    async removeAnnotation(annId) {
      if (!annId || !this.canManage) return;
      try {
        const resp = await fetch(
          `/api/locations/${encodeURIComponent(this.locationId)}/annotations/${encodeURIComponent(annId)}`,
          { method: "DELETE" }
        );
        const data = await resp.json();
        if (resp.ok && data.ok) {
          this.annotations = data.collection_annotations || [];
        }
      } catch (err) {
        this.errorMsg = String(err.message || err);
      }
    },
  }));

  // -----------------------------------------------------------------------
  // Phase 2 (Sprint 2E): Collapsible 3-Tier Workshop Hierarchy Tree
  // -----------------------------------------------------------------------
  Alpine.data(
    "locationHierarchyTree",
    (nodes = [], initialSelectedId = null, initialExpandedIds = [], initialShowCreate = false) => ({
      nodes: Array.isArray(nodes) ? nodes : [],
      nodeById: {},
      showCreateForm: Boolean(initialShowCreate),
      activeLocId: initialSelectedId !== null && initialSelectedId !== undefined ? Number(initialSelectedId) : null,
      expandedIds: Array.isArray(initialExpandedIds) ? initialExpandedIds.map((x) => Number(x)) : [],
      treeSearch: "",
      typeFilter: "all",

      init() {
        const map = {};
        for (const n of this.nodes) {
          if (n && n.id !== undefined && n.id !== null) {
            map[Number(n.id)] = n;
          }
        }
        this.nodeById = map;
        this._onExternalSelect = (ev) => {
          const lid = ev && ev.detail && ev.detail.locationId;
          if (lid) this.selectLocation(Number(lid));
        };
        document.addEventListener("beakerLocationSelected", this._onExternalSelect);
      },

      destroy() {
        if (this._onExternalSelect) {
          document.removeEventListener("beakerLocationSelected", this._onExternalSelect);
        }
      },

      isExpanded(id) {
        const num = Number(id);
        if (this.hasActiveFilter()) return true;
        return this.expandedIds.includes(num);
      },

      toggleExpand(id) {
        const num = Number(id);
        if (this.expandedIds.includes(num)) {
          this.expandedIds = this.expandedIds.filter((x) => x !== num);
        } else {
          this.expandedIds = [...this.expandedIds, num];
        }
      },

      expandAll() {
        this.expandedIds = this.nodes
          .filter((n) => Array.isArray(n.descendants) && n.descendants.length > 0)
          .map((n) => Number(n.id));
      },

      collapseAll() {
        this.expandedIds = [];
      },

      expandPathTo(id) {
        const node = this.nodeById[Number(id)];
        if (!node || !Array.isArray(node.ancestors)) return;
        const merged = new Set(this.expandedIds);
        node.ancestors.forEach((aid) => merged.add(Number(aid)));
        this.expandedIds = Array.from(merged);
      },

      selectLocation(id) {
        const num = Number(id);
        this.activeLocId = num;
        this.expandPathTo(num);
      },

      hasActiveFilter() {
        return this.treeSearch.trim() !== "" || this.typeFilter !== "all";
      },

      matchesSelf(node) {
        if (!node) return false;
        const q = this.treeSearch.trim().toLowerCase();
        const qOk = !q || String(node.q || "").includes(q);
        const tOk = this.typeFilter === "all" || node.group === this.typeFilter;
        return qOk && tOk;
      },

      isNodeVisible(id) {
        const node = this.nodeById[Number(id)];
        if (!node) return true;
        if (this.hasActiveFilter()) {
          if (this.matchesSelf(node)) return true;
          const desc = Array.isArray(node.descendants) ? node.descendants : [];
          return desc.some((did) => this.matchesSelf(this.nodeById[Number(did)]));
        }
        const anc = Array.isArray(node.ancestors) ? node.ancestors : [];
        return anc.every((aid) => this.expandedIds.includes(Number(aid)));
      },

      visibleCount() {
        return this.nodes.filter((n) => this.isNodeVisible(n.id)).length;
      },
    })
  );

  // -----------------------------------------------------------------------
  // Phase 2 (Sprint 2E+): Visual Cabinet Stage & Fullscreen Box Editor
  // -----------------------------------------------------------------------
  Alpine.data(
    "visualCabinetStage",
    (
      parentLocationId,
      initialChildren = [],
      canManage = false,
      canTriggerHardware = false,
      defaultChildType = "bin",
      defaultChildPrefix = "Fach"
    ) => ({
      parentLocationId: Number(parentLocationId),
      children: (Array.isArray(initialChildren) ? initialChildren : []).map((c) => ({
        ...c,
        visual_bbox: c.visual_bbox ? { ...c.visual_bbox } : null,
      })),
      canManage: Boolean(canManage),
      canTriggerHardware: Boolean(canTriggerHardware),
      defaultChildType: defaultChildType || "bin",
      defaultChildPrefix: (defaultChildPrefix || "Fach").trim() || "Fach",

      // Preview & hardware LED state
      editMode: false,
      fullscreenOpen: false,
      hoveredChildId: null,
      litChildIds: [],

      // Fullscreen staged editor state (discarded on Cancel, batch-saved on Save)
      editorChildren: [],
      editorBoxes: [],
      uidSeq: 1,
      selectedBoxUid: "",
      hoveredBoxUid: "",
      pendingAssignChildId: "",
      isDirty: false,
      _hadNameChanges: false,
      tool: "select",
      draftBox: null,
      interaction: null,
      saving: false,
      errorMsg: "",
      handles: ["nw", "n", "ne", "e", "se", "s", "sw", "w"],

      // Zoom & Pan (Component Review Inspector parity, up to 600%)
      minZoom: 1,
      maxZoom: 6,
      zoomScale: 1,
      panX: 0,
      panY: 0,
      isAnimatingZoom: false,
      animTimer: null,
      isPanning: false,
      spacePressed: false,
      activePointers: null,
      pinchStart: null,
      panDrag: null,
      suppressNextClick: false,
      crosshairVisible: false,
      crosshairX: 500,
      crosshairY: 500,
      previewMetrics: { w: 640, h: 420 },
      fsMetrics: { w: 960, h: 640 },

      // Sub-region Grid Popover (Rows × Columns inside a drawn block)
      regionGridPopover: {
        open: false,
        rect: null,
        rows: 4,
        cols: 5,
        namingStyle: "alpha",
        prefix: "",
        gapPct: 1.0,
      },

      // Right sidebar search & filter
      sidebarSearch: "",
      sidebarFilter: "all",
      showStatusOverlay: true,
      _cabinetUndoSnapshot: null,

      init() {
        this.activePointers = new Map();
        this._onLit = (ev) => {
          const ids = ((ev && ev.detail && ev.detail.locationIds) || []).map((x) => Number(x));
          if (!ids.length) return;
          const merged = new Set([...this.litChildIds, ...ids]);
          this.litChildIds = Array.from(merged);
        };
        this._onOff = (ev) => {
          const ids = ((ev && ev.detail && ev.detail.locationIds) || []).map((x) => Number(x));
          if (!ids.length) return;
          this.litChildIds = this.litChildIds.filter((x) => !ids.includes(Number(x)));
        };
        this._onResize = () => this.refreshStageMetrics();
        document.addEventListener("beakerBinLit", this._onLit);
        document.addEventListener("beakerBinOff", this._onOff);
        window.addEventListener("resize", this._onResize);
        this.$nextTick(() => this.refreshStageMetrics());
      },

      destroy() {
        if (this._onLit) document.removeEventListener("beakerBinLit", this._onLit);
        if (this._onOff) document.removeEventListener("beakerBinOff", this._onOff);
        if (this._onResize) window.removeEventListener("resize", this._onResize);
        this._unlockBodyScroll();
      },

      _lockBodyScroll() {
        if (document && document.body) {
          document.body.classList.add("cabinet-fs-modal-open");
        }
      },

      _unlockBodyScroll() {
        if (document && document.body) {
          document.body.classList.remove("cabinet-fs-modal-open");
        }
      },

      refreshStageMetrics() {
        const pvp = this.$refs.viewport;
        if (pvp && pvp.clientWidth > 0) {
          this.previewMetrics = {
            w: pvp.clientWidth,
            h: pvp.clientHeight || 360,
          };
        }
        const fstage = this.$refs.fsStage;
        if (fstage && fstage.offsetWidth > 0) {
          this.fsMetrics = {
            w: fstage.offsetWidth,
            h: fstage.offsetHeight || 540,
          };
        }
      },

      get mappedChildren() {
        return this.children.filter(
          (c) => c.visual_bbox && typeof c.visual_bbox.x === "number" && typeof c.visual_bbox.w === "number"
        );
      },

      get previewSpotlightRect() {
        if (this.hoveredChildId === null) return { x: 0, y: 0, w: 0, h: 0 };
        const ch = this.mappedChildren.find((c) => Number(c.id) === Number(this.hoveredChildId));
        if (!ch || !ch.visual_bbox) return { x: 0, y: 0, w: 0, h: 0 };
        return {
          x: ch.visual_bbox.x * 1000,
          y: ch.visual_bbox.y * 1000,
          w: ch.visual_bbox.w * 1000,
          h: ch.visual_bbox.h * 1000,
        };
      },

      get fsSpotlightRect() {
        if (!this.hoveredBoxUid) return { x: 0, y: 0, w: 0, h: 0 };
        const b = this.editorBoxes.find((x) => x.uid === this.hoveredBoxUid);
        if (!b) return { x: 0, y: 0, w: 0, h: 0 };
        return {
          x: b.x * 1000,
          y: b.y * 1000,
          w: b.w * 1000,
          h: b.h * 1000,
        };
      },

      get activeBox() {
        if (!this.selectedBoxUid) return null;
        return this.editorBoxes.find((b) => b.uid === this.selectedBoxUid) || null;
      },

      get pendingAssignChild() {
        if (!this.pendingAssignChildId) return null;
        return (
          this.editorChildren.find((c) => Number(c.id) === Number(this.pendingAssignChildId)) || null
        );
      },

      get mappedExistingCount() {
        const mappedSet = new Set(
          this.editorBoxes.filter((b) => b.childId).map((b) => Number(b.childId))
        );
        return this.editorChildren.filter((c) => mappedSet.has(Number(c.id))).length;
      },

      get totalCompartmentCount() {
        const newBoxes = this.editorBoxes.filter((b) => !b.childId).length;
        return this.editorChildren.length + newBoxes;
      },

      get filteredSidebarEntries() {
        const boxByChildId = new Map();
        const newEntries = [];
        this.editorBoxes.forEach((b) => {
          if (b.childId) {
            boxByChildId.set(Number(b.childId), b);
          } else {
            newEntries.push({
              key: "new-" + b.uid,
              boxUid: b.uid,
              childId: null,
              name: b.name || this.defaultChildPrefix,
              code: "BKR:LOC:neu",
              itemCount: 0,
              status: "new",
            });
          }
        });

        const existingEntries = this.editorChildren.map((ch) => {
          const box = boxByChildId.get(Number(ch.id)) || null;
          return {
            key: "ch-" + ch.id,
            boxUid: box ? box.uid : "",
            childId: Number(ch.id),
            name: box ? box.name : ch.name,
            code: ch.code || `BKR:LOC:${ch.id}`,
            itemCount: Number(ch.item_count) || 0,
            status: box ? "mapped" : "unmapped",
          };
        });

        const all = [...newEntries, ...existingEntries];
        const q = (this.sidebarSearch || "").trim().toLowerCase();
        return all.filter((entry) => {
          if (this.sidebarFilter === "mapped" && entry.status === "unmapped") return false;
          if (this.sidebarFilter === "unmapped" && entry.status !== "unmapped") return false;
          if (!q) return true;
          return (
            String(entry.name || "").toLowerCase().includes(q) ||
            String(entry.code || "").toLowerCase().includes(q)
          );
        });
      },

      get regionGridPreviewCells() {
        const pg = this.regionGridPopover;
        if (!pg || !pg.open || !pg.rect) return [];
        return this._computeSubGridCells(pg.rect, pg.rows, pg.cols, pg.gapPct);
      },

      _nextUid() {
        const id = `cbox-${this.uidSeq}`;
        this.uidSeq += 1;
        return id;
      },

      isLit(childId) {
        return this.litChildIds.includes(Number(childId));
      },

      isChildMapped(childId) {
        return this.editorBoxes.some((b) => Number(b.childId) === Number(childId));
      },

      boxCode(box) {
        if (!box || !box.childId) return "BKR:LOC:neu";
        const ch = this.editorChildren.find((c) => Number(c.id) === Number(box.childId));
        return (ch && ch.code) || `BKR:LOC:${box.childId}`;
      },

      boxItemCount(box) {
        if (!box || !box.childId) return 0;
        const ch = this.editorChildren.find((c) => Number(c.id) === Number(box.childId));
        return Number(ch && ch.item_count) || 0;
      },

      isBoxPblMapped(box) {
        if (!box || !box.childId) return false;
        const ch = this.editorChildren.find((c) => Number(c.id) === Number(box.childId));
        return Boolean(ch && ch.pbl_mapped);
      },

      boxScreenSize(bbox, isFs = false) {
        if (!bbox) return { w: 0, h: 0 };
        const m = isFs ? this.fsMetrics : this.previewMetrics;
        const scale = isFs ? Number(this.zoomScale) || 1 : 1;
        return {
          w: (Number(bbox.w) || 0) * (m.w || 640) * scale,
          h: (Number(bbox.h) || 0) * (m.h || 420) * scale,
        };
      },

      isBoxUltraTiny(bbox, isFs = false) {
        const sz = this.boxScreenSize(bbox, isFs);
        return sz.w < 26 || sz.h < 18;
      },

      shortBoxLabel(name, code, seqIdx, bbox, isFs = false) {
        const clean = String(name || "").trim();
        const sz = this.boxScreenSize(bbox, isFs);
        if (sz.w >= 120) {
          return clean.length > 20 ? clean.slice(0, 19) + "…" : clean || `#${seqIdx}`;
        }
        if (sz.w >= 72) {
          return clean.length > 10 ? clean.slice(0, 9) + "…" : clean || `#${seqIdx}`;
        }
        const parts = clean.split(/\s+/).filter(Boolean);
        const tail = parts.length > 1 ? parts[parts.length - 1] : clean;
        if (tail && tail.length <= 5) return tail;
        if (code && String(code).includes(":")) {
          const idToken = String(code).split(":").pop();
          if (idToken && idToken !== "neu" && idToken !== "new") return `#${idToken}`;
        }
        return tail ? tail.slice(0, 4) : `#${seqIdx}`;
      },

      markDirty() {
        this.isDirty = true;
      },

      openFullscreenEditor(startEditing = true) {
        this.uidSeq = 1;
        this.editorChildren = this.children.map((c) => ({
          ...c,
          visual_bbox: c.visual_bbox ? { ...c.visual_bbox } : null,
        }));
        this.editorBoxes = this.editorChildren
          .filter(
            (c) => c.visual_bbox && typeof c.visual_bbox.x === "number" && typeof c.visual_bbox.w === "number"
          )
          .map((c) => ({
            uid: this._nextUid(),
            childId: Number(c.id),
            name: c.name,
            hierarchy_type: c.hierarchy_type || this.defaultChildType,
            led_color: c.led_color || "#00e5ff",
            x: Number(c.visual_bbox.x),
            y: Number(c.visual_bbox.y),
            w: Number(c.visual_bbox.w),
            h: Number(c.visual_bbox.h),
          }));

        this.selectedBoxUid = this.editorBoxes.length ? this.editorBoxes[0].uid : "";
        this.hoveredBoxUid = "";
        this.pendingAssignChildId = "";
        this.isDirty = false;
        this._hadNameChanges = false;
        this.tool =
          this.canManage && startEditing && this.editorBoxes.length === 0 ? "draw" : "select";
        this.draftBox = null;
        this.interaction = null;
        this.errorMsg = "";
        this.sidebarSearch = "";
        this.sidebarFilter = "all";
        this.regionGridPopover.open = false;
        this.regionGridPopover.rect = null;
        this.zoomScale = 1;
        this.panX = 0;
        this.panY = 0;
        this.spacePressed = false;
        this.editMode = Boolean(this.canManage && startEditing);
        this.fullscreenOpen = true;
        this._lockBodyScroll();
        this.$nextTick(() => {
          this.refreshStageMetrics();
        });
      },

      toggleEditMode() {
        if (this.fullscreenOpen) {
          this.cancelFullscreenEditor();
        } else {
          this.openFullscreenEditor(true);
        }
      },

      cancelFullscreenEditor() {
        this.fullscreenOpen = false;
        this.editMode = false;
        this.interaction = null;
        this.draftBox = null;
        this.regionGridPopover.open = false;
        this.regionGridPopover.rect = null;
        this.pendingAssignChildId = "";
        this.hoveredBoxUid = "";
        this.spacePressed = false;
        this.isPanning = false;
        this.errorMsg = "";
        this.isDirty = false;
        this._unlockBodyScroll();
      },

      setTool(nextTool) {
        if (!this.canManage) return;
        this.tool = nextTool;
        this.draftBox = null;
        this.interaction = null;
        if (nextTool !== "grid") {
          this.regionGridPopover.open = false;
          this.regionGridPopover.rect = null;
        }
        if (nextTool !== "draw") {
          this.pendingAssignChildId = "";
        }
      },

      setHovered(childId) {
        this.hoveredChildId = childId ? Number(childId) : null;
        document
          .querySelectorAll(".subloc-card-row.is-stage-highlighted")
          .forEach((el) => el.classList.remove("is-stage-highlighted"));
        if (childId) {
          const row = document.getElementById(`subloc-row-${childId}`);
          if (row) row.classList.add("is-stage-highlighted");
        }
      },

      clearHovered() {
        this.hoveredChildId = null;
        document
          .querySelectorAll(".subloc-card-row.is-stage-highlighted")
          .forEach((el) => el.classList.remove("is-stage-highlighted"));
      },

      // ---------------------------------------------------------------------
      // Zoom & Pan (Fullscreen 75% Canvas)
      // ---------------------------------------------------------------------
      fsStageTransformStyle() {
        const s = Number(this.zoomScale) || 1;
        const x = Math.round((Number(this.panX) || 0) * 100) / 100;
        const y = Math.round((Number(this.panY) || 0) * 100) / 100;
        return `transform: translate(${x}px, ${y}px) scale(${s.toFixed(4)}); --cab-zoom: ${s.toFixed(4)};`;
      },

      fsBaseDimensions() {
        const stage = this.$refs.fsStage;
        if (!stage) return { w: this.fsMetrics.w || 800, h: this.fsMetrics.h || 540 };
        const w = stage.offsetWidth || this.fsMetrics.w || 800;
        const h = stage.offsetHeight || this.fsMetrics.h || 540;
        return { w, h };
      },

      fsViewportDimensions() {
        const vp = this.$refs.fsViewport;
        const { w, h } = this.fsBaseDimensions();
        if (!vp) return { vw: w, vh: h };
        return {
          vw: vp.clientWidth || vp.offsetWidth || w,
          vh: vp.clientHeight || vp.offsetHeight || h,
        };
      },

      clampPan(nx, ny, scale) {
        const { w, h } = this.fsBaseDimensions();
        if (!w || !h) return { x: 0, y: 0 };
        const effScale = Math.max(1, Number(scale) || 1);
        const maxPanX = w * Math.max(0.35, effScale * 0.52);
        const maxPanY = h * Math.max(0.35, effScale * 0.52);
        return {
          x: Math.max(-maxPanX, Math.min(maxPanX, Number(nx) || 0)),
          y: Math.max(-maxPanY, Math.min(maxPanY, Number(ny) || 0)),
        };
      },

      triggerZoomTransition() {
        this.isAnimatingZoom = true;
        if (this.animTimer) clearTimeout(this.animTimer);
        this.animTimer = setTimeout(() => {
          this.isAnimatingZoom = false;
        }, 220);
      },

      zoomAboutPoint(targetScale, px, py, animate = false) {
        this.refreshStageMetrics();
        const { w, h } = this.fsBaseDimensions();
        if (!w || !h) return;
        const { vw, vh } = this.fsViewportDimensions();
        const oldScale = this.zoomScale || 1;
        const nextScale = Math.max(this.minZoom, Math.min(this.maxZoom, targetScale));
        if (nextScale <= 1.005) {
          if (animate) this.triggerZoomTransition();
          this.zoomScale = 1;
          this.panX = 0;
          this.panY = 0;
          return;
        }
        const relX = px - vw / 2;
        const relY = py - vh / 2;
        const rawPanX = relX - ((relX - this.panX) / oldScale) * nextScale;
        const rawPanY = relY - ((relY - this.panY) / oldScale) * nextScale;
        const clamped = this.clampPan(rawPanX, rawPanY, nextScale);
        if (animate) this.triggerZoomTransition();
        this.zoomScale = nextScale;
        this.panX = clamped.x;
        this.panY = clamped.y;
      },

      stepZoom(direction) {
        const { vw, vh } = this.fsViewportDimensions();
        const factor = direction > 0 ? 1.35 : 1 / 1.35;
        this.zoomAboutPoint(this.zoomScale * factor, vw / 2, vh / 2, true);
      },

      resetZoom() {
        this.triggerZoomTransition();
        this.zoomScale = 1;
        this.panX = 0;
        this.panY = 0;
      },

      fitZoom() {
        this.resetZoom();
      },

      onWheelZoom(event) {
        const vp = this.$refs.fsViewport;
        if (!vp) return;
        const rect = vp.getBoundingClientRect();
        const px = event.clientX - rect.left;
        const py = event.clientY - rect.top;
        const factor = -event.deltaY > 0 ? 1.18 : 1 / 1.18;
        this.isAnimatingZoom = false;
        this.zoomAboutPoint(this.zoomScale * factor, px, py, false);
      },

      selectAndCenterBox(boxUid) {
        const box = this.editorBoxes.find((b) => b.uid === boxUid);
        if (!box) return;
        this.selectedBoxUid = box.uid;
        this.refreshStageMetrics();
        const { w, h } = this.fsBaseDimensions();
        if (!w || !h) return;

        const cxNorm = box.x + box.w / 2;
        const cyNorm = box.y + box.h / 2;
        let nextScale = Math.max(1, Number(this.zoomScale) || 1);
        const screenW = box.w * w * nextScale;
        const screenH = box.h * h * nextScale;
        if (screenW < 76 || screenH < 46) {
          const boost = Math.max(76 / Math.max(8, box.w * w), 46 / Math.max(8, box.h * h));
          nextScale = Math.min(3.6, Math.max(nextScale, Math.max(1.6, boost)));
        }
        const clamped =
          nextScale <= 1.01
            ? { x: 0, y: 0 }
            : this.clampPan((0.5 - cxNorm) * w * nextScale, (0.5 - cyNorm) * h * nextScale, nextScale);
        this.triggerZoomTransition();
        this.zoomScale = nextScale;
        this.panX = clamped.x;
        this.panY = clamped.y;
      },

      // ---------------------------------------------------------------------
      // Canvas Pointer & Box Drawing / Moving / Resizing
      // ---------------------------------------------------------------------
      _fsNormPoint(evt) {
        const stage = this.$refs.fsStage;
        if (!stage) return { x: 0, y: 0 };
        const rect = stage.getBoundingClientRect();
        const x = Math.max(0, Math.min(1, (evt.clientX - rect.left) / Math.max(1, rect.width)));
        const y = Math.max(0, Math.min(1, (evt.clientY - rect.top) / Math.max(1, rect.height)));
        return { x, y };
      },

      _applyResize(orig, handle, dx, dy) {
        const minS = 0.005;
        let x1 = orig.x;
        let y1 = orig.y;
        let x2 = orig.x + orig.w;
        let y2 = orig.y + orig.h;

        if (handle.includes("w")) x1 = Math.max(0, Math.min(x2 - minS, orig.x + dx));
        if (handle.includes("e")) x2 = Math.min(1, Math.max(x1 + minS, orig.x + orig.w + dx));
        if (handle.includes("n")) y1 = Math.max(0, Math.min(y2 - minS, orig.y + dy));
        if (handle.includes("s")) y2 = Math.min(1, Math.max(y1 + minS, orig.y + orig.h + dy));

        return {
          x: Number(x1.toFixed(4)),
          y: Number(y1.toFixed(4)),
          w: Number(Math.max(minS, x2 - x1).toFixed(4)),
          h: Number(Math.max(minS, y2 - y1).toFixed(4)),
        };
      },

      onFsPointerDown(evt) {
        const isMiddle = evt.pointerType === "mouse" && evt.button === 1;
        if (evt.pointerType === "mouse" && evt.button !== 0 && evt.button !== 1) return;
        if (isMiddle) evt.preventDefault();

        this.activePointers.set(evt.pointerId, { x: evt.clientX, y: evt.clientY });
        if (this.activePointers.size === 2) {
          const pts = Array.from(this.activePointers.values());
          const vpRect = this.$refs.fsViewport
            ? this.$refs.fsViewport.getBoundingClientRect()
            : { left: 0, top: 0 };
          this.pinchStart = {
            dist: Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y)),
            scale: this.zoomScale,
            midX: (pts[0].x + pts[1].x) / 2 - vpRect.left,
            midY: (pts[0].y + pts[1].y) / 2 - vpRect.top,
          };
          this.panDrag = null;
          this.interaction = null;
          this.draftBox = null;
          return;
        }

        const forcePan = Boolean(this.spacePressed || isMiddle || !this.canManage);
        const onBox = evt.target && evt.target.closest(".cabinet-fs-box, button");

        if (!forcePan && this.canManage && (this.tool === "draw" || this.tool === "grid")) {
          if (evt.target && evt.target.closest("button")) return;
          evt.preventDefault();
          if (evt.currentTarget && evt.currentTarget.setPointerCapture && evt.pointerId !== undefined) {
            try {
              evt.currentTarget.setPointerCapture(evt.pointerId);
            } catch (_e) {}
          }
          this.regionGridPopover.open = false;
          const pt = this._fsNormPoint(evt);
          this.draftBox = { x: pt.x, y: pt.y, w: 0.006, h: 0.006 };
          this.interaction = {
            mode: this.tool === "grid" ? "draw-grid" : "draw-box",
            pointerId: evt.pointerId,
            startPt: pt,
          };
          return;
        }

        if (!forcePan && onBox) {
          return;
        }

        // Background pan (or background click-to-deselect if pointer does not move)
        this.panDrag = {
          pointerId: evt.pointerId,
          startX: evt.clientX,
          startY: evt.clientY,
          originPanX: this.panX,
          originPanY: this.panY,
          forcePan,
          captured: false,
          startedOnEmpty: !onBox,
        };
      },

      startFsBoxMove(evt, box) {
        if (!this.canManage || this.spacePressed || (evt.pointerType === "mouse" && evt.button !== 0)) {
          return;
        }
        if (this.tool !== "select") return;
        if (evt.target && evt.target.closest("button, .cabinet-fs-handle")) return;
        evt.preventDefault();
        evt.stopPropagation();
        this.selectedBoxUid = box.uid;
        const vp = this.$refs.fsViewport;
        if (vp && vp.setPointerCapture && evt.pointerId !== undefined) {
          try {
            vp.setPointerCapture(evt.pointerId);
          } catch (_e) {}
        }
        const pt = this._fsNormPoint(evt);
        this.interaction = {
          mode: "move",
          pointerId: evt.pointerId,
          targetUid: box.uid,
          startPt: pt,
          origBox: { x: box.x, y: box.y, w: box.w, h: box.h },
          moved: false,
        };
      },

      startFsBoxResize(evt, box, handle) {
        if (!this.canManage || this.spacePressed || (evt.pointerType === "mouse" && evt.button !== 0)) {
          return;
        }
        evt.preventDefault();
        evt.stopPropagation();
        this.selectedBoxUid = box.uid;
        const vp = this.$refs.fsViewport;
        if (vp && vp.setPointerCapture && evt.pointerId !== undefined) {
          try {
            vp.setPointerCapture(evt.pointerId);
          } catch (_e) {}
        }
        const pt = this._fsNormPoint(evt);
        this.interaction = {
          mode: "resize",
          pointerId: evt.pointerId,
          handle,
          targetUid: box.uid,
          startPt: pt,
          origBox: { x: box.x, y: box.y, w: box.w, h: box.h },
          moved: false,
        };
      },

      onFsPointerMove(evt) {
        // Update subtle drawing crosshair
        if (this.canManage && (this.tool === "draw" || this.tool === "grid") && !this.spacePressed) {
          const cpt = this._fsNormPoint(evt);
          this.crosshairX = Math.round(cpt.x * 1000);
          this.crosshairY = Math.round(cpt.y * 1000);
          this.crosshairVisible = true;
        } else {
          this.crosshairVisible = false;
        }

        if (this.activePointers.has(evt.pointerId)) {
          this.activePointers.set(evt.pointerId, { x: evt.clientX, y: evt.clientY });
        }

        // Two-finger pinch zoom
        if (this.activePointers.size === 2 && this.pinchStart) {
          evt.preventDefault();
          const pts = Array.from(this.activePointers.values());
          const dist = Math.max(10, Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y));
          const nextScale = this.pinchStart.scale * (dist / this.pinchStart.dist);
          this.zoomAboutPoint(nextScale, this.pinchStart.midX, this.pinchStart.midY, false);
          this.suppressNextClick = true;
          return;
        }

        // Active draw / move / resize interaction
        if (this.interaction && this.interaction.pointerId === evt.pointerId) {
          evt.preventDefault();
          const pt = this._fsNormPoint(evt);
          const act = this.interaction;

          if (act.mode === "draw-box" || act.mode === "draw-grid") {
            const x0 = Math.min(act.startPt.x, pt.x);
            const y0 = Math.min(act.startPt.y, pt.y);
            const w = Math.max(0.005, Math.min(1 - x0, Math.abs(pt.x - act.startPt.x)));
            const h = Math.max(0.005, Math.min(1 - y0, Math.abs(pt.y - act.startPt.y)));
            this.draftBox = {
              x: Number(x0.toFixed(4)),
              y: Number(y0.toFixed(4)),
              w: Number(w.toFixed(4)),
              h: Number(h.toFixed(4)),
            };
            return;
          }

          const target = this.editorBoxes.find((b) => b.uid === act.targetUid);
          if (!target || !act.origBox) return;
          const dx = pt.x - act.startPt.x;
          const dy = pt.y - act.startPt.y;
          if (!act.moved && (Math.abs(dx) > 0.0008 || Math.abs(dy) > 0.0008)) {
            this.pushCabinetUndoSnapshot();
            act.moved = true;
          }

          if (act.mode === "move") {
            const nx = Math.max(0, Math.min(1 - act.origBox.w, act.origBox.x + dx));
            const ny = Math.max(0, Math.min(1 - act.origBox.h, act.origBox.y + dy));
            target.x = Number(nx.toFixed(4));
            target.y = Number(ny.toFixed(4));
          } else if (act.mode === "resize") {
            const next = this._applyResize(act.origBox, act.handle, dx, dy);
            target.x = next.x;
            target.y = next.y;
            target.w = next.w;
            target.h = next.h;
          }
          if (act.moved) this.markDirty();
          return;
        }

        // Background or Space+Drag panning
        if (this.panDrag && this.panDrag.pointerId === evt.pointerId) {
          const dx = evt.clientX - this.panDrag.startX;
          const dy = evt.clientY - this.panDrag.startY;
          const threshold = this.panDrag.forcePan ? 2 : 5;
          if (!this.panDrag.captured && Math.hypot(dx, dy) > threshold) {
            this.panDrag.captured = true;
            this.isPanning = true;
            this.suppressNextClick = true;
            const vp = this.$refs.fsViewport;
            if (vp && vp.setPointerCapture) {
              try {
                vp.setPointerCapture(evt.pointerId);
              } catch (_e) {}
            }
          }
          if (this.panDrag.captured) {
            evt.preventDefault();
            const clamped = this.clampPan(
              this.panDrag.originPanX + dx,
              this.panDrag.originPanY + dy,
              this.zoomScale
            );
            this.panX = clamped.x;
            this.panY = clamped.y;
          }
        }
      },

      onFsPointerUp(evt) {
        this.activePointers.delete(evt.pointerId);
        if (this.activePointers.size < 2) {
          this.pinchStart = null;
        }

        if (this.interaction && this.interaction.pointerId === evt.pointerId) {
          const act = this.interaction;
          this.interaction = null;

          if (act.mode === "draw-box") {
            if (this.draftBox && this.draftBox.w >= 0.006 && this.draftBox.h >= 0.006) {
              this._commitDrawnSingleBox(this.draftBox);
            }
            this.draftBox = null;
          } else if (act.mode === "draw-grid") {
            if (this.draftBox && this.draftBox.w >= 0.015 && this.draftBox.h >= 0.015) {
              this.regionGridPopover.rect = { ...this.draftBox };
              this.regionGridPopover.open = true;
            }
            this.draftBox = null;
          }
          return;
        }

        if (this.panDrag && this.panDrag.pointerId === evt.pointerId) {
          const wasCaptured = this.panDrag.captured;
          const startedOnEmpty = this.panDrag.startedOnEmpty;
          this.panDrag = null;
          this.isPanning = false;
          if (!wasCaptured && startedOnEmpty && !this.spacePressed && this.tool === "select") {
            this.selectedBoxUid = "";
          }
        }
      },

      onFsBoxClick(box) {
        if (this.suppressNextClick) {
          this.suppressNextClick = false;
          return;
        }
        if (!box) return;
        this.selectedBoxUid = box.uid;
      },

      // ---------------------------------------------------------------------
      // Box Creation, Region-Grid Subdivision, Duplicate, Delete & Nudging
      // ---------------------------------------------------------------------
      _suggestNextName(baseName = "") {
        const existingNames = new Set(
          [
            ...this.editorChildren.map((c) => String(c.name || "").trim().toLowerCase()),
            ...this.editorBoxes.map((b) => String(b.name || "").trim().toLowerCase()),
          ].filter(Boolean)
        );
        if (baseName) {
          const m = String(baseName).match(/^(.*?)(\d+)$/);
          if (m) {
            let num = Number(m[2]) + 1;
            const prefix = m[1];
            while (existingNames.has(`${prefix}${num}`.trim().toLowerCase())) {
              num += 1;
            }
            return `${prefix}${num}`;
          }
          let copyIdx = 2;
          while (existingNames.has(`${baseName} ${copyIdx}`.trim().toLowerCase())) {
            copyIdx += 1;
          }
          return `${baseName} ${copyIdx}`;
        }

        let seq = this.editorBoxes.length + 1;
        while (existingNames.has(`${this.defaultChildPrefix} ${seq}`.toLowerCase())) {
          seq += 1;
        }
        return `${this.defaultChildPrefix} ${seq}`;
      },

      _commitDrawnSingleBox(rect) {
        this.pushCabinetUndoSnapshot();
        let assignedChildId = null;
        let boxName = "";
        let boxHt = this.defaultChildType;
        let ledColor = "#00e5ff";

        if (this.pendingAssignChildId) {
          const ch = this.editorChildren.find(
            (c) => Number(c.id) === Number(this.pendingAssignChildId)
          );
          if (ch) {
            // Remove any older box tied to this child
            this.editorBoxes = this.editorBoxes.filter(
              (b) => Number(b.childId) !== Number(ch.id)
            );
            assignedChildId = Number(ch.id);
            boxName = ch.name;
            boxHt = ch.hierarchy_type || this.defaultChildType;
            ledColor = ch.led_color || "#00e5ff";
          }
          this.pendingAssignChildId = "";
        } else {
          boxName = this._suggestNextName();
        }

        const newBox = {
          uid: this._nextUid(),
          childId: assignedChildId,
          name: boxName,
          hierarchy_type: boxHt,
          led_color: ledColor,
          x: rect.x,
          y: rect.y,
          w: rect.w,
          h: rect.h,
        };
        this.editorBoxes = [...this.editorBoxes, newBox];
        this.selectedBoxUid = newBox.uid;
        this.markDirty();
      },

      _computeSubGridCells(rect, rowsRaw, colsRaw, gapPctRaw = 1.0) {
        const rows = Math.max(1, Math.min(20, Math.round(Number(rowsRaw) || 1)));
        const cols = Math.max(1, Math.min(24, Math.round(Number(colsRaw) || 1)));
        const relGap = Math.max(0, Math.min(0.08, (Number(gapPctRaw) || 0) / 100));

        const gapX = cols > 1 ? Math.min(rect.w * relGap, (rect.w * 0.32) / (cols - 1)) : 0;
        const gapY = rows > 1 ? Math.min(rect.h * relGap, (rect.h * 0.32) / (rows - 1)) : 0;
        const cellW = Math.max(0.004, (rect.w - (cols - 1) * gapX) / cols);
        const cellH = Math.max(0.004, (rect.h - (rows - 1) * gapY) / rows);

        const cells = [];
        for (let r = 0; r < rows; r += 1) {
          for (let c = 0; c < cols; c += 1) {
            const cx = Math.min(1 - cellW, rect.x + c * (cellW + gapX));
            const cy = Math.min(1 - cellH, rect.y + r * (cellH + gapY));
            cells.push({
              r,
              c,
              x: Number(cx.toFixed(4)),
              y: Number(cy.toFixed(4)),
              w: Number(Math.min(cellW, 1 - cx).toFixed(4)),
              h: Number(Math.min(cellH, 1 - cy).toFixed(4)),
            });
          }
        }
        return cells;
      },

      cancelRegionGridPopover() {
        this.regionGridPopover.open = false;
        this.regionGridPopover.rect = null;
      },

      commitRegionGridPopover() {
        const pg = this.regionGridPopover;
        if (!pg.open || !pg.rect) return;
        const cells = this._computeSubGridCells(pg.rect, pg.rows, pg.cols, pg.gapPct);
        if (!cells.length) return;

        const cleanPrefix = (pg.prefix || "").trim();
        const style = (pg.namingStyle || "alpha").trim().toLowerCase();
        const createdBoxes = [];
        let seq = 0;

        cells.forEach((cell) => {
          seq += 1;
          const rowLetter = cell.r < 26 ? String.fromCharCode(65 + cell.r) : `R${cell.r + 1}`;
          let label = "";
          if (style === "numeric") {
            label = `${cleanPrefix || this.defaultChildPrefix} ${seq}`;
          } else if (style === "grid") {
            const coord = `R${cell.r + 1}-C${cell.c + 1}`;
            label = cleanPrefix ? `${cleanPrefix} ${coord}` : coord;
          } else {
            const coord = `${rowLetter}${cell.c + 1}`;
            label = cleanPrefix ? `${cleanPrefix} ${coord}` : `${this.defaultChildPrefix} ${coord}`;
          }

          createdBoxes.push({
            uid: this._nextUid(),
            childId: null,
            name: label.slice(0, 120),
            hierarchy_type: this.defaultChildType,
            led_color: "#00e5ff",
            x: cell.x,
            y: cell.y,
            w: cell.w,
            h: cell.h,
          });
        });

        this.pushCabinetUndoSnapshot();
        this.editorBoxes = [...this.editorBoxes, ...createdBoxes];
        this.selectedBoxUid = createdBoxes[0].uid;
        this.regionGridPopover.open = false;
        this.regionGridPopover.rect = null;
        this.tool = "select";
        this.markDirty();
      },

      duplicateSelectedBox() {
        if (!this.canManage || !this.activeBox) return;
        this.pushCabinetUndoSnapshot();
        const src = this.activeBox;
        const stepRight = src.x + src.w + 0.006 + src.w <= 1 ? src.w + 0.006 : 0.018;
        const stepDown = stepRight === src.w + 0.006 ? 0 : 0.018;
        const nx = Number(Math.max(0, Math.min(1 - src.w, src.x + stepRight)).toFixed(4));
        const ny = Number(Math.max(0, Math.min(1 - src.h, src.y + stepDown)).toFixed(4));

        const copy = {
          uid: this._nextUid(),
          childId: null,
          name: this._suggestNextName(src.name),
          hierarchy_type: src.hierarchy_type || this.defaultChildType,
          led_color: "#00e5ff",
          x: nx,
          y: ny,
          w: src.w,
          h: src.h,
        };
        this.editorBoxes = [...this.editorBoxes, copy];
        this.selectedBoxUid = copy.uid;
        this.markDirty();
      },

      deleteBoxByUid(uid) {
        if (!this.canManage || !uid) return;
        const idx = this.editorBoxes.findIndex((b) => b.uid === uid);
        if (idx < 0) return;
        this.pushCabinetUndoSnapshot();
        const [removed] = this.editorBoxes.splice(idx, 1);
        if (removed) {
          this._lastDeletedCabinetBoxUndo = {
            idx,
            box: JSON.parse(JSON.stringify(removed)),
          };
        }
        if (this.hoveredBoxUid === uid) this.hoveredBoxUid = "";
        if (this.selectedBoxUid === uid) {
          const next = this.editorBoxes[Math.min(idx, this.editorBoxes.length - 1)];
          this.selectedBoxUid = next ? next.uid : "";
        }
        this.markDirty();
      },

      pushCabinetUndoSnapshot() {
        try {
          this._cabinetUndoSnapshot = {
            editorBoxes: JSON.parse(JSON.stringify(this.editorBoxes || [])),
            selectedBoxUid: this.selectedBoxUid || "",
          };
        } catch (_e) {}
      },

      showCabinetUndoToast() {
        if (typeof window.showBeakerToast === "function") {
          const msg =
            (typeof window.beakerT === "function" && window.beakerT("shortcuts.action_undone")) ||
            "Action undone";
          window.showBeakerToast(msg, { testId: "beaker-undo-toast" });
        }
      },

      undoDeleteCabinetBox() {
        if (!this.canManage) return false;
        const snap = this._cabinetUndoSnapshot;
        if (snap) {
          this.editorBoxes = snap.editorBoxes;
          this.selectedBoxUid = snap.selectedBoxUid || "";
          this._cabinetUndoSnapshot = null;
          this._lastDeletedCabinetBoxUndo = null;
          this.markDirty();
          this.showCabinetUndoToast();
          return true;
        }
        if (!this._lastDeletedCabinetBoxUndo) return false;
        const u = this._lastDeletedCabinetBoxUndo;
        const insertAt = Math.max(0, Math.min(u.idx, this.editorBoxes.length));
        this.editorBoxes.splice(insertAt, 0, u.box);
        this.selectedBoxUid = u.box.uid || "";
        this._lastDeletedCabinetBoxUndo = null;
        this.markDirty();
        this.showCabinetUndoToast();
        return true;
      },

      stepActiveCabinetBox(delta) {
        if (!Array.isArray(this.editorBoxes) || this.editorBoxes.length === 0) return;
        const curIdx = this.editorBoxes.findIndex((b) => b.uid === this.selectedBoxUid);
        const nextIdx =
          curIdx < 0
            ? delta >= 0
              ? 0
              : this.editorBoxes.length - 1
            : (curIdx + delta + this.editorBoxes.length) % this.editorBoxes.length;
        const nextBox = this.editorBoxes[nextIdx];
        if (nextBox) {
          this.selectedBoxUid = nextBox.uid;
        }
      },

      printActiveChildLabel() {
        const targetId =
          this.activeBox && this.activeBox.childId
            ? this.activeBox.childId
            : this.locationId || "";
        if (!targetId || typeof window === "undefined") return;
        window.location.href = `/labels/print?type=location&id=${encodeURIComponent(targetId)}`;
      },

      deleteSelectedBox() {
        if (!this.activeBox) return;
        this.deleteBoxByUid(this.activeBox.uid);
      },

      nudgeSelectedBox(dxPx, dyPx) {
        if (!this.canManage || !this.activeBox) return;
        this.pushCabinetUndoSnapshot();
        this.refreshStageMetrics();
        const { w, h } = this.fsBaseDimensions();
        const normDx = dxPx / Math.max(200, w);
        const normDy = dyPx / Math.max(200, h);
        const b = this.activeBox;
        b.x = Number(Math.max(0, Math.min(1 - b.w, b.x + normDx)).toFixed(4));
        b.y = Number(Math.max(0, Math.min(1 - b.h, b.y + normDy)).toFixed(4));
        this.markDirty();
      },

      onFullscreenKeydown(evt) {
        if (!this.fullscreenOpen) return;
        const isInput = window.beakerIsTypingFocused(evt);

        if (evt.key === "Escape") {
          if (window.BeakerShortcuts && window.BeakerShortcuts.isOpen()) {
            evt.preventDefault();
            window.BeakerShortcuts.close();
            return;
          }
          if (this.regionGridPopover.open) {
            evt.preventDefault();
            this.cancelRegionGridPopover();
            return;
          }
          if (this.tool === "draw" || this.tool === "grid") {
            evt.preventDefault();
            this.setTool("select");
            return;
          }
          if (this.pendingAssignChildId) {
            evt.preventDefault();
            this.pendingAssignChildId = "";
            return;
          }
          if (isInput) {
            if (document.activeElement && typeof document.activeElement.blur === "function") {
              document.activeElement.blur();
            }
            return;
          }
          if (this.selectedBoxUid) {
            evt.preventDefault();
            this.selectedBoxUid = "";
            return;
          }
          if (!this.isDirty && !this.saving) {
            evt.preventDefault();
            this.cancelFullscreenEditor();
          }
          return;
        }

        if (isInput) return;

        if (evt.code === "Space" || evt.key === " ") {
          evt.preventDefault();
          this.spacePressed = true;
          return;
        }

        if (evt.key === "?" && window.BeakerShortcuts) {
          evt.preventDefault();
          window.BeakerShortcuts.toggle("cabinet");
          return;
        }

        if (!evt.metaKey && !evt.ctrlKey && !evt.altKey) {
          const k = evt.key.toLowerCase();
          if (evt.key === "+" || evt.key === "=") {
            evt.preventDefault();
            this.stepZoom(1);
            return;
          }
          if (evt.key === "-") {
            evt.preventDefault();
            this.stepZoom(-1);
            return;
          }
          if (k === "0" || k === "f") {
            evt.preventDefault();
            this.fitZoom();
            return;
          }
          if (k === "h") {
            evt.preventDefault();
            this.showStatusOverlay = !this.showStatusOverlay;
            return;
          }
          if (k === "l") {
            if (this.activeBox && this.activeBox.childId) {
              evt.preventDefault();
              this.triggerLedTestById(this.activeBox.childId);
            }
            return;
          }
          if (k === "p") {
            evt.preventDefault();
            this.printActiveChildLabel();
            return;
          }
          if (evt.key === "Enter") {
            if (this.activeBox && this.activeBox.childId) {
              evt.preventDefault();
              this.openCompartment({ id: this.activeBox.childId });
            }
            return;
          }
          if (!evt.shiftKey && evt.key === "ArrowLeft") {
            evt.preventDefault();
            this.stepActiveCabinetBox(-1);
            return;
          }
          if (!evt.shiftKey && evt.key === "ArrowRight") {
            evt.preventDefault();
            this.stepActiveCabinetBox(1);
            return;
          }
        }

        if (!this.canManage) return;

        if ((evt.metaKey || evt.ctrlKey) && !evt.shiftKey && evt.key.toLowerCase() === "z") {
          if (this.undoDeleteCabinetBox()) {
            evt.preventDefault();
          }
          return;
        }

        if ((evt.metaKey || evt.ctrlKey) && evt.key.toLowerCase() === "s") {
          evt.preventDefault();
          if (!this.saving) {
            this.saveBatch();
          }
          return;
        }

        if ((evt.metaKey || evt.ctrlKey) && evt.key.toLowerCase() === "d") {
          if (this.activeBox) {
            evt.preventDefault();
            this.duplicateSelectedBox();
          }
          return;
        }

        if (!evt.metaKey && !evt.ctrlKey && !evt.altKey) {
          const k = evt.key.toLowerCase();
          if (k === "v") {
            evt.preventDefault();
            this.setTool("select");
            return;
          }
          if (k === "b" || k === "n") {
            evt.preventDefault();
            this.setTool(this.tool === "draw" ? "select" : "draw");
            return;
          }
          if (k === "g") {
            evt.preventDefault();
            this.setTool("grid");
            return;
          }
          if (k === "d" && this.activeBox) {
            evt.preventDefault();
            this.duplicateSelectedBox();
            return;
          }
        }

        if ((evt.key === "Delete" || evt.key === "Backspace") && this.activeBox) {
          evt.preventDefault();
          this.deleteSelectedBox();
          return;
        }

        if (this.activeBox && evt.shiftKey && evt.key.startsWith("Arrow")) {
          evt.preventDefault();
          const step = 5;
          if (evt.key === "ArrowLeft") this.nudgeSelectedBox(-step, 0);
          else if (evt.key === "ArrowRight") this.nudgeSelectedBox(step, 0);
          else if (evt.key === "ArrowUp") this.nudgeSelectedBox(0, -step);
          else if (evt.key === "ArrowDown") this.nudgeSelectedBox(0, step);
        }
      },

      onFullscreenKeyup(evt) {
        if (evt.code === "Space" || evt.key === " ") {
          this.spacePressed = false;
        }
      },

      // ---------------------------------------------------------------------
      // Right Sidebar Properties & Sub-Compartment List Interactions
      // ---------------------------------------------------------------------
      onActiveBoxNameInput() {
        if (!this.activeBox) return;
        if (this.activeBox.childId) {
          const ch = this.editorChildren.find((c) => Number(c.id) === Number(this.activeBox.childId));
          if (ch && ch.name !== this.activeBox.name) {
            this._hadNameChanges = true;
          }
        }
        this.markDirty();
      },

      onActiveBoxAssignChange(val) {
        if (!this.canManage || !this.activeBox) return;
        const box = this.activeBox;
        if (val === "__new__" || !val) {
          box.childId = null;
          if (!String(box.name || "").trim()) {
            box.name = this._suggestNextName();
          }
          this.markDirty();
          return;
        }

        const cid = Number(val);
        const targetChild = this.editorChildren.find((c) => Number(c.id) === cid);
        if (!targetChild) return;

        // Unassign any other box currently holding cid so each child has at most 1 box
        this.editorBoxes.forEach((other) => {
          if (other.uid !== box.uid && Number(other.childId) === cid) {
            other.childId = null;
            other.name = this._suggestNextName(other.name);
          }
        });

        box.childId = cid;
        box.name = targetChild.name;
        box.hierarchy_type = targetChild.hierarchy_type || this.defaultChildType;
        box.led_color = targetChild.led_color || "#00e5ff";
        this.markDirty();
      },

      assignChildToActiveBox(childId) {
        if (!this.canManage || !this.activeBox || !childId) return;
        this.onActiveBoxAssignChange(String(childId));
      },

      onSidebarEntryClick(entry) {
        if (!entry) return;
        if (entry.boxUid) {
          this.selectAndCenterBox(entry.boxUid);
          return;
        }
        if (this.canManage && entry.childId) {
          this.pendingAssignChildId = String(entry.childId);
          this.tool = "draw";
        }
      },

      // ---------------------------------------------------------------------
      // Atomic Batch Save, Navigation & Pick-by-Light Test
      // ---------------------------------------------------------------------
      async saveBatch() {
        if (!this.canManage || this.saving) return;
        this.saving = true;
        this.errorMsg = "";

        const payloadItems = this.editorBoxes.map((b, idx) => {
          const cleanName = String(b.name || "").trim() || `${this.defaultChildPrefix} ${idx + 1}`;
          return {
            child_id: b.childId ? Number(b.childId) : null,
            name: cleanName,
            hierarchy_type: b.hierarchy_type || this.defaultChildType,
            visual_bbox: {
              x: b.x,
              y: b.y,
              w: b.w,
              h: b.h,
            },
          };
        });

        try {
          const resp = await fetch(
            `/api/locations/${encodeURIComponent(this.parentLocationId)}/bboxes/batch`,
            {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                clear_unlisted: true,
                items: payloadItems,
              }),
            }
          );
          const data = await resp.json();
          if (!resp.ok || !data.ok) {
            this.errorMsg = data.detail || "Could not save visual regions.";
            return;
          }

          if (Array.isArray(data.children)) {
            this.children = data.children.map((c) => ({
              id: c.id,
              name: c.name,
              code: c.code,
              hierarchy_type: c.hierarchy_type,
              visual_bbox: c.visual_bbox ? { ...c.visual_bbox } : null,
              item_count: Number(c.item_count) || 0,
              pbl_mapped: Boolean(c.pbl_mapped),
              led_color: c.led_color || "#00e5ff",
            }));
          }

          const needsTreeSync = Number(data.created_count) > 0 || this._hadNameChanges;
          this.fullscreenOpen = false;
          this.editMode = false;
          this.isDirty = false;
          this._unlockBodyScroll();

          const url = `/locations/${encodeURIComponent(this.parentLocationId)}`;
          if (needsTreeSync) {
            window.location.href = url;
          } else if (window.htmx && document.getElementById("location-detail-pane")) {
            window.htmx.ajax("GET", url, { target: "#location-detail-pane", swap: "innerHTML" });
          }
        } catch (err) {
          this.errorMsg = String(err.message || err);
        } finally {
          this.saving = false;
        }
      },

      openCompartment(child) {
        if (!child || !child.id || this.fullscreenOpen) return;
        const url = `/locations/${encodeURIComponent(child.id)}`;
        document.dispatchEvent(
          new CustomEvent("beakerLocationSelected", { detail: { locationId: Number(child.id) } })
        );
        if (window.htmx && document.getElementById("location-detail-pane")) {
          window.htmx.ajax("GET", url, { target: "#location-detail-pane", swap: "innerHTML" });
          if (window.history && typeof window.history.pushState === "function") {
            window.history.pushState({}, "", url);
          }
        } else {
          window.location.href = url;
        }
      },

      triggerLedTestById(childId) {
        const ch =
          this.editorChildren.find((c) => Number(c.id) === Number(childId)) ||
          this.children.find((c) => Number(c.id) === Number(childId));
        if (ch) {
          this.triggerLedTest(ch);
        }
      },

      async triggerLedTest(child) {
        if (!child || !child.id) return;
        const cid = Number(child.id);
        if (!this.litChildIds.includes(cid)) {
          this.litChildIds = [...this.litChildIds, cid];
        }
        if (this.canTriggerHardware && child.pbl_mapped) {
          try {
            await fetch(`/hardware/locations/${encodeURIComponent(cid)}/illuminate`, {
              method: "POST",
              credentials: "same-origin",
            });
            document.dispatchEvent(
              new CustomEvent("beakerBinLit", { detail: { locationIds: [cid] } })
            );
          } catch (_err) {}
        }
        setTimeout(() => {
          if (!child.pbl_mapped) {
            this.litChildIds = this.litChildIds.filter((x) => x !== cid);
          }
        }, 2600);
      },
    })
  );

  // -----------------------------------------------------------------------
  // Phase 2 (Sprint 2E): Cabinet Spotlight Overlay synced with Pick-by-Light
  // -----------------------------------------------------------------------
  Alpine.data("locationSpotlight", (locationId) => ({
    locationId: Number(locationId),
    isLit: false,

    init() {
      const drawerScope = window.BeakerPickByLight && window.BeakerPickByLight.scopes;
      if (drawerScope) {
        const key = String(this.locationId);
        if ((drawerScope.drawer && drawerScope.drawer.has(key)) || (drawerScope.page && drawerScope.page.has(key))) {
          this.isLit = true;
        }
      }
      this._onLit = (ev) => {
        const ids = ((ev && ev.detail && ev.detail.locationIds) || []).map((x) => Number(x));
        if (ids.includes(this.locationId)) {
          this.isLit = true;
        }
      };
      this._onOff = (ev) => {
        const ids = ((ev && ev.detail && ev.detail.locationIds) || []).map((x) => Number(x));
        if (ids.includes(this.locationId)) {
          this.isLit = false;
        }
      };
      document.addEventListener("beakerBinLit", this._onLit);
      document.addEventListener("beakerBinOff", this._onOff);
    },

    destroy() {
      if (this._onLit) document.removeEventListener("beakerBinLit", this._onLit);
      if (this._onOff) document.removeEventListener("beakerBinOff", this._onOff);
    },
  }));

  // -----------------------------------------------------------------------
  // Phase 2: Touch-Optimized Kiosk PIN Pad (Modal & Inline) + Idle Auto-Logout
  // -----------------------------------------------------------------------
  function createKioskPinController(extraProps = {}) {
    return {
      pin: "",
      errorText: "",
      submitting: false,
      cooldown: 0,
      _cooldownTimer: null,
      rfidUid: "",
      rfidSubmitting: false,
      rfidCooldown: 0,
      _rfidCooldownTimer: null,
      rfidStatusText: "",
      nfcSupported: typeof window !== "undefined" && typeof window.NDEFReader !== "undefined",
      nfcScanning: false,
      _nfcAbort: null,
      _wedgeBuffer: "",
      _wedgeStartTs: 0,
      _wedgeLastTs: 0,
      ...extraProps,

      appendDigit(digit) {
        if (this.submitting || this.cooldown > 0) return;
        const clean = String(digit || "").replace(/\D+/g, "");
        if (!clean || this.pin.length >= 6) return;
        this.pin = (this.pin + clean).slice(0, 6);
        this.errorText = "";
      },

      backspace() {
        if (this.submitting || this.cooldown > 0 || !this.pin.length) return;
        this.pin = this.pin.slice(0, -1);
      },

      clearPin() {
        if (this.submitting) return;
        this.pin = "";
        if (this.cooldown <= 0) this.errorText = "";
      },

      focusPinFallback() {
        if (typeof this.mode === "string") {
          this.mode = "pin";
        }
        setTimeout(() => {
          if (this.$refs && this.$refs.pinInput && typeof this.$refs.pinInput.focus === "function") {
            this.$refs.pinInput.focus();
          }
        }, 35);
      },

      startCooldown(seconds) {
        if (this._cooldownTimer && typeof clearInterval === "function") {
          clearInterval(this._cooldownTimer);
        }
        this.cooldown = Math.max(1, Number(seconds) || 60);
        const updateRateMsg = () => {
          const tpl =
            (window.BEAKER_I18N && window.BEAKER_I18N.auth && window.BEAKER_I18N.auth.pin_rate_limited) ||
            "Too many failed attempts. Locked for {seconds}s.";
          this.errorText = tpl.replace("{seconds}", String(this.cooldown));
        };
        updateRateMsg();
        if (typeof setInterval === "function") {
          this._cooldownTimer = setInterval(() => {
            this.cooldown = Math.max(0, this.cooldown - 1);
            if (this.cooldown <= 0) {
              if (typeof clearInterval === "function") clearInterval(this._cooldownTimer);
              this._cooldownTimer = null;
              this.errorText = "";
            } else {
              updateRateMsg();
            }
          }, 1000);
        }
      },

      startRfidCooldown(seconds) {
        if (this._rfidCooldownTimer && typeof clearInterval === "function") {
          clearInterval(this._rfidCooldownTimer);
        }
        this.rfidCooldown = Math.max(1, Number(seconds) || 60);
        const updateMsg = () => {
          const tpl =
            (window.BEAKER_I18N && window.BEAKER_I18N.auth && window.BEAKER_I18N.auth.rfid_rate_limited) ||
            "Too many failed badge scans ({seconds}s). Please use your Kiosk PIN below.";
          this.errorText = tpl.replace("{seconds}", String(this.rfidCooldown));
        };
        updateMsg();
        if (typeof setInterval === "function") {
          this._rfidCooldownTimer = setInterval(() => {
            this.rfidCooldown = Math.max(0, this.rfidCooldown - 1);
            if (this.rfidCooldown <= 0) {
              if (typeof clearInterval === "function") clearInterval(this._rfidCooldownTimer);
              this._rfidCooldownTimer = null;
              if (this.cooldown <= 0) this.errorText = "";
            } else {
              updateMsg();
            }
          }, 1000);
        }
      },

      onWedgeKeydown(ev) {
        if (!ev || ev.ctrlKey || ev.metaKey || ev.altKey) return;
        const tgt = ev.target;
        const tgtId = (tgt && tgt.id) || "";
        if (tgtId === "login-username" || tgtId === "login-password") return;
        if (tgt && tgt.dataset && tgt.dataset.rfidField === "1") return;

        const now = Date.now();
        if (ev.key === "Enter") {
          const elapsed = now - (this._wedgeStartTs || now);
          const buf = this._wedgeBuffer || "";
          const hasHexOrSep = /[A-Fa-f:\-_]/.test(buf);
          const isRapidWedge = buf.length >= 4 && (hasHexOrSep || buf.length >= 7 || elapsed < 320);
          this._wedgeBuffer = "";
          this._wedgeStartTs = 0;
          this._wedgeLastTs = 0;
          if (isRapidWedge && this.rfidCooldown <= 0 && !this.rfidSubmitting) {
            ev.preventDefault();
            this.pin = "";
            this.rfidUid = buf;
            this.submitRfid(buf);
          }
          return;
        }

        if (typeof ev.key === "string" && ev.key.length === 1 && /^[0-9A-Za-z:\-_]$/.test(ev.key)) {
          if (now - this._wedgeLastTs > 90) {
            this._wedgeBuffer = "";
            this._wedgeStartTs = now;
          }
          if (!this._wedgeStartTs) this._wedgeStartTs = now;
          this._wedgeBuffer += ev.key;
          this._wedgeLastTs = now;
        }
      },

      stopWebNfc() {
        if (this._nfcAbort) {
          try {
            this._nfcAbort.abort();
          } catch (_e) {}
          this._nfcAbort = null;
        }
        this.nfcScanning = false;
      },

      async startWebNfcLogin() {
        if (!this.nfcSupported || this.nfcScanning || this.rfidCooldown > 0) return;
        this.errorText = "";
        this.rfidStatusText =
          (window.BEAKER_I18N && window.BEAKER_I18N.auth && window.BEAKER_I18N.auth.rfid_nfc_waiting) ||
          "Hold your badge near the NFC reader...";
        try {
          const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
          this._nfcAbort = ctrl;
          this.nfcScanning = true;
          const reader = new window.NDEFReader();
          await reader.scan(ctrl ? { signal: ctrl.signal } : undefined);
          reader.onreading = (event) => {
            const serial = String((event && event.serialNumber) || "").trim();
            this.stopWebNfc();
            if (serial) {
              this.rfidUid = serial;
              this.submitRfid(serial);
            } else {
              this.rfidStatusText = "";
              this.errorText = "NFC tag has no readable UID — please enter your Kiosk PIN.";
              this.focusPinFallback();
            }
          };
          reader.onreadingerror = () => {
            this.stopWebNfc();
            this.rfidStatusText = "";
            this.errorText = "NFC read failed — please enter your Kiosk PIN.";
            this.focusPinFallback();
          };
        } catch (_err) {
          this.stopWebNfc();
          this.rfidStatusText = "";
          this.errorText = "Web NFC unavailable — please use USB badge reader or Kiosk PIN.";
          this.focusPinFallback();
        }
      },

      async submitRfid(explicitUid) {
        const rawUid = String(explicitUid !== undefined ? explicitUid : this.rfidUid || "").trim();
        const cleanUid = rawUid.replace(/[\s:\-_.]/g, "").toUpperCase();
        if (this.rfidSubmitting || this.rfidCooldown > 0 || cleanUid.length < 4) {
          return;
        }
        this.rfidSubmitting = true;
        this.errorText = "";
        this.rfidStatusText = "";
        try {
          const resp = await fetch("/api/auth/rfid", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ rfid_uid: cleanUid }),
          });
          let data = {};
          try {
            data = await resp.json();
          } catch (_jsonErr) {}

          if (resp.status === 429) {
            this.rfidUid = "";
            this.startRfidCooldown(data.retry_after_seconds || 60);
            this.focusPinFallback();
            return;
          }
          if (!resp.ok || !data.ok) {
            this.rfidUid = "";
            this.errorText = data.detail || "Badge not recognized — please enter your Kiosk PIN.";
            this.focusPinFallback();
            return;
          }

          this.stopWebNfc();
          const dest = this.nextUrl || (window.location.pathname === "/login" ? "/" : window.location.href);
          window.location.assign(dest);
        } catch (err) {
          this.rfidUid = "";
          this.errorText = String((err && err.message) || err || "Badge check failed — please enter your Kiosk PIN.");
          this.focusPinFallback();
        } finally {
          this.rfidSubmitting = false;
        }
      },

      async submitPin() {
        const cleanPin = String(this.pin || "").replace(/\D+/g, "");
        if (this.submitting || this.cooldown > 0 || cleanPin.length < 4 || cleanPin.length > 6) {
          return;
        }
        this.submitting = true;
        this.errorText = "";
        try {
          const resp = await fetch("/api/auth/pin", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ pin: cleanPin }),
          });
          let data = {};
          try {
            data = await resp.json();
          } catch (_jsonErr) {}

          if (resp.status === 429) {
            this.pin = "";
            this.startCooldown(data.retry_after_seconds || 60);
            return;
          }
          if (!resp.ok || !data.ok) {
            this.pin = "";
            if (typeof data.attempts_remaining === "number") {
              const tpl =
                (window.BEAKER_I18N && window.BEAKER_I18N.auth && window.BEAKER_I18N.auth.pin_attempts_left) ||
                "Invalid PIN ({count} attempt(s) left).";
              this.errorText = tpl.replace("{count}", String(data.attempts_remaining));
            } else {
              this.errorText = data.detail || "Invalid kiosk PIN.";
            }
            return;
          }

          this.stopWebNfc();
          const dest = this.nextUrl || (window.location.pathname === "/login" ? "/" : window.location.href);
          window.location.assign(dest);
        } catch (err) {
          this.errorText = String((err && err.message) || err || "PIN verification failed.");
        } finally {
          this.submitting = false;
        }
      },
    };
  }

  Alpine.data("kioskPinModal", () =>
    createKioskPinController({
      nextUrl: "",
      init() {
        window.addEventListener("open-pin-modal", () => this.openModal());
      },
      openModal() {
        this.resetPinState();
        if (this.$refs && this.$refs.pinDialog && typeof this.$refs.pinDialog.showModal === "function") {
          this.$refs.pinDialog.showModal();
          setTimeout(() => {
            if (this.$refs.pinInput && typeof this.$refs.pinInput.focus === "function") {
              this.$refs.pinInput.focus();
            }
          }, 40);
        }
      },
      closeModal() {
        this.stopWebNfc();
        if (this.$refs && this.$refs.pinDialog && typeof this.$refs.pinDialog.close === "function") {
          this.$refs.pinDialog.close();
        }
      },
      resetPinState() {
        this.stopWebNfc();
        this.pin = "";
        this.rfidUid = "";
        this.rfidStatusText = "";
        this._wedgeBuffer = "";
        if (this.cooldown <= 0 && this.rfidCooldown <= 0) this.errorText = "";
        this.submitting = false;
        this.rfidSubmitting = false;
      },
    }));

  Alpine.data("kioskPinPadInline", (initialMode = "password", initialPinError = "", nextUrl = "/") =>
    createKioskPinController({
      mode: initialMode === "pin" ? "pin" : "password",
      errorText: initialPinError || "",
      nextUrl: nextUrl || "/",
    }));

  Alpine.data("rfidEnrollField", (initialUid = "") => ({
    uid: initialUid || "",
    nfcSupported: typeof window !== "undefined" && typeof window.NDEFReader !== "undefined",
    scanning: false,
    hintText: "",
    _lastKeyTs: 0,
    _burstLen: 0,
    onKeydown(ev) {
      if (!ev) return;
      const now = Date.now();
      if (ev.key === "Enter") {
        const isBurst = this._burstLen >= 4 && now - this._lastKeyTs < 90;
        this._burstLen = 0;
        this.uid = String(this.uid || "").replace(/[\s:\-_.]/g, "").toUpperCase();
        if (isBurst) {
          ev.preventDefault();
          this.hintText = "Badge UID captured.";
        }
        return;
      }
      if (typeof ev.key === "string" && ev.key.length === 1) {
        if (now - this._lastKeyTs < 80) {
          this._burstLen += 1;
        } else {
          this._burstLen = 1;
        }
        this._lastKeyTs = now;
      }
    },
    async scanNfc() {
      if (!this.nfcSupported || this.scanning) return;
      this.scanning = true;
      this.hintText = "Hold badge near NFC reader...";
      try {
        const reader = new window.NDEFReader();
        await reader.scan();
        reader.onreading = (event) => {
          const serial = String((event && event.serialNumber) || "")
            .replace(/[\s:\-_.]/g, "")
            .toUpperCase();
          this.scanning = false;
          if (serial) {
            this.uid = serial;
            this.hintText = "NFC badge scanned.";
          } else {
            this.hintText = "NFC tag has no readable UID.";
          }
        };
        reader.onreadingerror = () => {
          this.scanning = false;
          this.hintText = "NFC read error.";
        };
      } catch (_err) {
        this.scanning = false;
        this.hintText = "Web NFC unavailable on this device.";
      }
    },
  }));

  // =========================================================================
  // LMWiki Markdown Autocomplete & Live Preview Controllers
  // =========================================================================

  window.attachBeakerMarkdownInputGuards = function attachBeakerMarkdownInputGuards(ta) {
    if (!ta || ta.__beakerMdGuardsAttached || typeof ta.addEventListener !== "function") return;
    ta.__beakerMdGuardsAttached = true;

    ta.addEventListener("keypress", (ev) => {
      const expected = ta.__beakerSuppressNextChar;
      if (!expected) return;
      if (
        (expected === "\n" && (ev.key === "Enter" || ev.keyCode === 13 || ev.charCode === 13)) ||
        ev.key === expected
      ) {
        ev.preventDefault();
      }
    });

    ta.addEventListener("beforeinput", (ev) => {
      const expected = ta.__beakerSuppressNextChar;
      if (!expected) return;
      const isEnterInput =
        expected === "\n" &&
        (ev.inputType === "insertLineBreak" ||
          ev.inputType === "insertParagraph" ||
          ev.data === "\n" ||
          ev.data === "\r");
      if (isEnterInput || ev.data === expected) {
        ev.preventDefault();
      }
      ta.__beakerSuppressNextChar = null;
    });

    ta.addEventListener("keyup", () => {
      ta.__beakerSuppressNextChar = null;
    });
  };

  window.handleBeakerMarkdownKeydown = function handleBeakerMarkdownKeydown(ev, ta, onMutate) {
    if (!ev || !ta) return false;
    window.attachBeakerMarkdownInputGuards(ta);
    ta.__beakerSuppressNextChar = null;
    if (ev.isComposing || ev.keyCode === 229) return false;
    const val = ta.value || "";
    const start = typeof ta.selectionStart === "number" ? ta.selectionStart : 0;
    const end = typeof ta.selectionEnd === "number" ? ta.selectionEnd : start;
    const lineStart = start > 0 ? val.lastIndexOf("\n", start - 1) + 1 : 0;
    const nextNl = val.indexOf("\n", start);
    const lineEnd = nextNl === -1 ? val.length : nextNl;
    const currentLine = val.slice(lineStart, lineEnd);
    const beforeCursor = val.slice(lineStart, start);
    const afterCursor = val.slice(start, lineEnd);

    // 1. Tab / Shift+Tab 2-space indent & outdent without losing focus
    if (ev.key === "Tab" && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      ev.preventDefault();
      const effectiveEnd = end > lineStart && val[end - 1] === "\n" ? end - 1 : end;
      const endNl = val.indexOf("\n", effectiveEnd);
      const blockEnd = endNl === -1 ? val.length : endNl;
      const rawBlock = val.slice(lineStart, blockEnd);
      const lines = rawBlock.split("\n");

      if (!ev.shiftKey) {
        const indented = lines.map((l) => "  " + l).join("\n");
        ta.setRangeText(indented, lineStart, blockEnd, "preserve");
        if (start === end) {
          ta.setSelectionRange(start + 2, start + 2);
        } else {
          const newStart = start === lineStart ? lineStart : start + 2;
          const newEnd = end + 2 * lines.length;
          ta.setSelectionRange(newStart, newEnd);
        }
        if (typeof onMutate === "function") onMutate();
      } else {
        let firstRemoved = 0;
        let totalRemoved = 0;
        const outdented = lines
          .map((l, idx) => {
            let rem = 0;
            if (l.startsWith("  ")) rem = 2;
            else if (l.startsWith(" ") || l.startsWith("\t")) rem = 1;
            if (idx === 0) firstRemoved = rem;
            totalRemoved += rem;
            return rem > 0 ? l.slice(rem) : l;
          })
          .join("\n");
        if (totalRemoved > 0) {
          ta.setRangeText(outdented, lineStart, blockEnd, "preserve");
          const newStart = Math.max(lineStart, start - firstRemoved);
          const newEnd = Math.max(newStart, end - totalRemoved);
          ta.setSelectionRange(newStart, newEnd);
          if (typeof onMutate === "function") onMutate();
        }
      }
      return true;
    }

    // 2. Enter list & blockquote continuation + smart exit on empty prefix
    if (
      ev.key === "Enter" &&
      !ev.shiftKey &&
      !ev.ctrlKey &&
      !ev.metaKey &&
      !ev.altKey &&
      start === end
    ) {
      // 2a. Task checklist: ^(\s*[-*+]\s+\[[ xX]\]\s+)
      if (/^\s*[-*+]\s+\[[ xX]\]\s*$/.test(currentLine)) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        ta.setRangeText("", lineStart, lineEnd, "end");
        ta.setSelectionRange(lineStart, lineStart);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
      const taskMatch = beforeCursor.match(/^(\s*)([-*+])\s+\[[ xX]\]\s+/);
      if (taskMatch) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        const insertText = "\n" + taskMatch[1] + taskMatch[2] + " [ ] ";
        ta.setRangeText(insertText, start, end, "end");
        const pos = start + insertText.length;
        ta.setSelectionRange(pos, pos);
        if (typeof onMutate === "function") onMutate();
        return true;
      }

      // 2b. Unordered list: ^(\s*[-*+]\s+)
      if (/^\s*[-*+]\s+$/.test(currentLine)) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        ta.setRangeText("", lineStart, lineEnd, "end");
        ta.setSelectionRange(lineStart, lineStart);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
      const ulMatch = beforeCursor.match(/^(\s*[-*+]\s+)/);
      if (ulMatch) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        const insertText = "\n" + ulMatch[1];
        ta.setRangeText(insertText, start, end, "end");
        const pos = start + insertText.length;
        ta.setSelectionRange(pos, pos);
        if (typeof onMutate === "function") onMutate();
        return true;
      }

      // 2c. Ordered list: ^(\s*)(\d+)(\.\s+)
      if (/^\s*\d+\.\s+$/.test(currentLine)) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        ta.setRangeText("", lineStart, lineEnd, "end");
        ta.setSelectionRange(lineStart, lineStart);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
      const olMatch = beforeCursor.match(/^(\s*)(\d+)(\.\s+)/);
      if (olMatch) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        const nextNum = parseInt(olMatch[2], 10) + 1;
        const insertText = "\n" + olMatch[1] + String(nextNum) + olMatch[3];
        ta.setRangeText(insertText, start, end, "end");
        const pos = start + insertText.length;
        ta.setSelectionRange(pos, pos);
        if (typeof onMutate === "function") onMutate();
        return true;
      }

      // 2d. Blockquote: ^(\s*>\s+)
      if (/^\s*>\s*$/.test(currentLine)) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        ta.setRangeText("", lineStart, lineEnd, "end");
        ta.setSelectionRange(lineStart, lineStart);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
      const bqMatch = beforeCursor.match(/^(\s*>\s+)/);
      if (bqMatch) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "\n";
        const insertText = "\n" + bqMatch[1];
        ta.setRangeText(insertText, start, end, "end");
        const pos = start + insertText.length;
        ta.setSelectionRange(pos, pos);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
    }

    // 3. Auto-pairing for fenced code blocks (typing 3rd backtick at line start)
    if (ev.key === "`" && !ev.ctrlKey && !ev.metaKey && start === end) {
      const fenceMatch = beforeCursor.match(/^(\s*)``$/);
      if (fenceMatch && /^\s*$/.test(afterCursor)) {
        const existingFences = (val.match(/^\s*```/gm) || []).length;
        if (existingFences % 2 === 0) {
          ev.preventDefault();
          ta.__beakerSuppressNextChar = "`";
          const indent = fenceMatch[1] || "";
          const insertion = "`\n" + indent + "\n" + indent + "```";
          ta.setRangeText(insertion, start, end, "end");
          const cursorPos = start + 2 + indent.length;
          ta.setSelectionRange(cursorPos, cursorPos);
          if (typeof onMutate === "function") onMutate();
          return true;
        }
      }
    }

    // 4. Auto-pairing for wikilinks (typing second '[' -> [[|]] when not followed by ']]')
    if (ev.key === "[" && !ev.ctrlKey && !ev.metaKey && start === end) {
      const prevIsSingleBracket =
        start >= 1 && val[start - 1] === "[" && (start < 2 || val[start - 2] !== "[");
      const followedByClosing = val.slice(start, start + 2) === "]]";
      if (prevIsSingleBracket && !followedByClosing) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "[";
        ta.setRangeText("[]]", start, end, "end");
        const cursorPos = start + 1;
        ta.setSelectionRange(cursorPos, cursorPos);
        if (typeof onMutate === "function") onMutate();
        return true;
      }
    }

    // 5. Overtype auto-paired closing ']]' when user types ']' inside an open '[['
    if (ev.key === "]" && !ev.ctrlKey && !ev.metaKey && start === end && val[start] === "]") {
      const lastOpen = beforeCursor.lastIndexOf("[[");
      const lastClose = beforeCursor.lastIndexOf("]]");
      if (lastOpen !== -1 && lastOpen > lastClose) {
        ev.preventDefault();
        ta.__beakerSuppressNextChar = "]";
        ta.setSelectionRange(start + 1, start + 1);
        return true;
      }
    }

    return false;
  };

  window.handleBeakerMarkdownInput = function handleBeakerMarkdownInput(ev, ta) {
    if (!ev || !ta || typeof ev.inputType !== "string" || !ev.inputType.startsWith("insert")) {
      return false;
    }
    const start = typeof ta.selectionStart === "number" ? ta.selectionStart : 0;
    const end = typeof ta.selectionEnd === "number" ? ta.selectionEnd : start;
    if (start !== end) return false;

    const val = ta.value || "";
    const lineStart = start > 0 ? val.lastIndexOf("\n", start - 1) + 1 : 0;
    const nextNl = val.indexOf("\n", start);
    const lineEnd = nextNl === -1 ? val.length : nextNl;
    const beforeCursor = val.slice(lineStart, start);
    const afterCursor = val.slice(start, lineEnd);

    // Dead-key fallback (e.g. macOS QWERTZ backtick composition) for ``` code fences
    const fenceMatch = beforeCursor.match(/^(\s*)```$/);
    if (fenceMatch && /^\s*$/.test(afterCursor)) {
      const totalFences = (val.match(/^\s*```/gm) || []).length;
      if (totalFences % 2 === 1) {
        const indent = fenceMatch[1] || "";
        const suffix = "\n" + indent + "\n" + indent + "```";
        ta.setRangeText(suffix, start, start, "end");
        const cursorPos = start + 1 + indent.length;
        ta.setSelectionRange(cursorPos, cursorPos);
        return true;
      }
    }

    // Input-level fallback for [[ wikilink pairing when keyboard layout bypasses keydown '['
    if (
      start >= 2 &&
      val.slice(start - 2, start) === "[[" &&
      (start < 3 || val[start - 3] !== "[") &&
      val.slice(start, start + 2) !== "]]" &&
      ev.data === "["
    ) {
      ta.setRangeText("]]", start, start, "end");
      ta.setSelectionRange(start, start);
      return true;
    }

    return false;
  };

  function getBeakerStorage() {
    try {
      if (window && window.localStorage) return window.localStorage;
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_e) {}
    return null;
  }

  function getBeakerFetch() {
    if (window && typeof window.fetch === "function") return window.fetch.bind(window);
    if (typeof fetch === "function") return fetch;
    return null;
  }

  function encodeBeakerFormPairs(pairs) {
    return pairs
      .map(([k, v]) => encodeURIComponent(String(k)) + "=" + encodeURIComponent(String(v == null ? "" : v)))
      .join("&");
  }

  function stripBeakerFlashQueryParams(rawSearch, omitSet) {
    const clean = String(rawSearch || "").replace(/^\?/, "");
    if (!clean) return "";
    const kept = [];
    for (const part of clean.split("&")) {
      if (!part) continue;
      const eqIdx = part.indexOf("=");
      const rawKey = eqIdx >= 0 ? part.slice(0, eqIdx) : part;
      let decodedKey = rawKey;
      try {
        decodedKey = decodeURIComponent(rawKey.replace(/\+/g, " "));
      } catch (_e) {}
      if (omitSet.has(decodedKey)) continue;
      kept.push(part);
    }
    return kept.join("&");
  }

  function getBeakerQueryFlag(rawSearch, keyName) {
    const clean = String(rawSearch || "").replace(/^\?/, "");
    if (!clean) return "";
    for (const part of clean.split("&")) {
      if (!part) continue;
      const eqIdx = part.indexOf("=");
      const rawKey = eqIdx >= 0 ? part.slice(0, eqIdx) : part;
      const rawVal = eqIdx >= 0 ? part.slice(eqIdx + 1) : "";
      let k = rawKey;
      let v = rawVal;
      try {
        k = decodeURIComponent(rawKey.replace(/\+/g, " "));
        v = decodeURIComponent(rawVal.replace(/\+/g, " "));
      } catch (_e) {}
      if (k === keyName) return v;
    }
    return "";
  }

  const RESERVED_WIKI_SUBPATHS = new Set([
    "/wiki/save",
    "/wiki/preview",
    "/wiki/import",
    "/wiki/sync",
    "/wiki/categories",
  ]);
  const TRANSIENT_WIKI_QUERY_KEYS = new Set([
    "saved",
    "imported",
    "deleted",
    "synced",
    "overview",
    "error",
  ]);

  window.getBeakerWikiLastRouteKey = function () {
    const body = document && document.body;
    const authMode =
      body && typeof body.getAttribute === "function"
        ? String(body.getAttribute("data-auth-mode") || "").trim().toLowerCase()
        : "";
    const username =
      body && typeof body.getAttribute === "function"
        ? String(body.getAttribute("data-current-user") || "").trim()
        : "";
    if (authMode === "local" && username) {
      return "beaker:wiki:last_route:" + username;
    }
    return "beaker:wiki:last_route";
  };

  window.isValidBeakerWikiSubroute = function (route) {
    if (!route || typeof route !== "string") return false;
    const trimmed = route.trim();
    if (!trimmed.startsWith("/wiki/") || trimmed.startsWith("//")) return false;
    if (trimmed.includes("..") || trimmed.includes("\\") || trimmed.includes("://")) return false;
    if (/[\r\n\t]/.test(trimmed)) return false;
    const pathOnly = trimmed.split("?")[0].split("#")[0];
    if (RESERVED_WIKI_SUBPATHS.has(pathOnly.toLowerCase())) return false;
    if (pathOnly === "/wiki/new") return true;
    if (/^\/wiki\/[a-z0-9][a-z0-9_-]*(?:\/edit)?$/i.test(pathOnly)) return true;
    return false;
  };

  window.normalizeBeakerWikiSubroute = function (pathname, search) {
    const cleanPath = String(pathname || "").trim();
    if (!window.isValidBeakerWikiSubroute(cleanPath)) return "";
    const filteredQs = stripBeakerFlashQueryParams(search, TRANSIENT_WIKI_QUERY_KEYS);
    return filteredQs ? cleanPath + "?" + filteredQs : cleanPath;
  };

  window.saveBeakerWikiLastRoute = function (route) {
    if (!window.isValidBeakerWikiSubroute(route)) return false;
    const store = getBeakerStorage();
    if (!store) return false;
    try {
      store.setItem(window.getBeakerWikiLastRouteKey(), route.trim());
      return true;
    } catch (_e) {
      return false;
    }
  };

  window.resetBeakerWikiLastRoute = function () {
    const store = getBeakerStorage();
    if (!store) return false;
    try {
      store.setItem(window.getBeakerWikiLastRouteKey(), "/wiki");
      return true;
    } catch (_e) {
      return false;
    }
  };

  window.getBeakerWikiLastRoute = function () {
    const store = getBeakerStorage();
    if (!store) return "";
    try {
      const val = store.getItem(window.getBeakerWikiLastRouteKey());
      return val ? String(val).trim() : "";
    } catch (_e) {
      return "";
    }
  };

  window.syncBeakerWikiCurrentLocation = function () {
    const loc = window && window.location;
    if (!loc) return;
    const pathname = String(loc.pathname || "");
    const search = String(loc.search || "");
    if (pathname === "/wiki") {
      const resetEl =
        document &&
        typeof document.querySelector === "function" &&
        document.querySelector('[data-wiki-overview-reset="true"]');
      if (
        resetEl ||
        getBeakerQueryFlag(search, "overview") === "1" ||
        getBeakerQueryFlag(search, "deleted") === "1"
      ) {
        window.resetBeakerWikiLastRoute();
      }
      return;
    }
    const normalized = window.normalizeBeakerWikiSubroute(pathname, search);
    if (normalized) {
      window.saveBeakerWikiLastRoute(normalized);
    }
  };

  window.handleBeakerWikiOverviewLinkClick = function (_ev) {
    window.resetBeakerWikiLastRoute();
  };

  window.handleBeakerWikiMainNavClick = function (ev) {
    if (!ev || ev.defaultPrevented) return false;
    if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return false;
    if (typeof ev.button === "number" && ev.button !== 0) return false;
    const saved = window.getBeakerWikiLastRoute();
    if (!window.isValidBeakerWikiSubroute(saved)) return false;
    const loc = (window && window.location) || {};
    const curPath = String(loc.pathname || "");
    const curSearch = String(loc.search || "");
    const currentNorm = window.normalizeBeakerWikiSubroute(curPath, curSearch) || (curPath + curSearch);
    if (currentNorm === saved || curPath === saved) {
      return false;
    }
    ev.preventDefault();
    if (window.location) {
      if (typeof window.location.assign === "function") {
        window.location.assign(saved);
      } else {
        window.location.href = saved;
      }
    }
    return true;
  };

  window.buildBeakerMissingWikiNewUrl = function (slug, label, returnToSlug) {
    const pairs = [["slug", String(slug || "").trim()]];
    const cleanLabel = String(label || "").trim();
    const cleanReturn = String(returnToSlug || "").trim();
    if (cleanLabel) pairs.push(["title", cleanLabel]);
    if (cleanReturn && /^[a-z0-9](?:[a-z0-9_-]{0,138}[a-z0-9])?$/i.test(cleanReturn)) {
      pairs.push(["return_to", cleanReturn.toLowerCase()]);
    }
    return "/wiki/new?" + encodeBeakerFormPairs(pairs);
  };

  if (document && typeof document.addEventListener === "function") {
    document.addEventListener("click", (ev) => {
      if (!ev || !ev.target || typeof ev.target.closest !== "function") return;
      const overviewLink = ev.target.closest("[data-wiki-overview-link]");
      if (overviewLink) {
        window.handleBeakerWikiOverviewLinkClick(ev);
        return;
      }
      const mainNavLink = ev.target.closest("[data-wiki-main-nav], #sidebar-nav-wiki, #kiosk-nav-wiki");
      if (mainNavLink) {
        window.handleBeakerWikiMainNavClick(ev);
      }
    });
  }

  window.syncBeakerWikiCurrentLocation();

  async function postBeakerWikiPreview(paramsObj, signal) {
    const fetchFn = getBeakerFetch();
    if (!fetchFn) return null;
    const bodyEncoded = encodeBeakerFormPairs([
      ["body", paramsObj.body || ""],
      ["linked_item_ids", paramsObj.linkedItemIds || ""],
      ["linked_project_ids", paramsObj.linkedProjectIds || ""],
      ["linked_location_ids", paramsObj.linkedLocationIds || ""],
    ]);
    return fetchFn("/wiki/preview", {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
      },
      body: bodyEncoded,
      signal: signal || undefined,
    });
  }

  Alpine.data("wikiEditor", () => ({
    viewMode: "split",
    inserterOpen: false,
    inserterKind: "item",
    inserterQuery: "",
    inserterResults: [],
    inserterLoading: false,
    categoryModalOpen: false,
    newCatNameDe: "",
    newCatNameEn: "",
    newCatSaving: false,
    newCatError: "",
    previewTimer: null,
    previewAbort: null,
    previewSeq: 0,
    isDirty: false,
    draftRestored: false,
    allowUnload: false,
    initialState: null,
    draftKey: "",
    originalSlug: "",
    returnTo: "",
    missingLinkDialogOpen: false,
    pendingMissingSlug: "",
    pendingMissingLabel: "",
    missingLinkSaving: false,
    missingLinkSaveError: "",
    visibilityMenuOpen: false,
    visibility: "public",
    collaborators: [],
    collaboratorCandidates: [],
    projectsAccessMap: {},
    selectedCandidateUsername: "",
    selectedCandidateLevel: "editor",
    linkedProjectTokensVersion: 0,
    _hasAccessDom: false,
    _beforeUnloadHandler: null,

    getRootEl() {
      return (
        this.$root ||
        (document && typeof document.querySelector === "function"
          ? document.querySelector(".wiki-editor-root")
          : null)
      );
    },

    getFormEl() {
      const root = this.getRootEl();
      if (root && typeof root.querySelector === "function") {
        const found = root.querySelector("#wiki-editor-form");
        if (found) return found;
      }
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-editor-form")
        : null;
    },

    getTitleInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-title-input")
        : null;
    },

    getCategorySelect() {
      return (
        (this.$refs && this.$refs.categorySelect) ||
        (document && typeof document.getElementById === "function"
          ? document.getElementById("wiki-type-select")
          : null)
      );
    },

    getSlugInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-slug-input")
        : null;
    },

    getTagsInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-tags-input")
        : null;
    },

    getSourcesInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-sources-input")
        : null;
    },

    getVisibilityInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-visibility-input")
        : null;
    },

    getCollaboratorsInput() {
      return document && typeof document.getElementById === "function"
        ? document.getElementById("wiki-collaborators-input")
        : null;
    },

    setVisibility(mode) {
      const norm = mode === "shared" || mode === "private" ? mode : "public";
      this.visibility = norm;
      this.visibilityMenuOpen = false;
      const visEl = this.getVisibilityInput();
      if (visEl) visEl.value = norm;
      this.updateDirtyState();
      this.persistDraft();
    },

    availableCandidates() {
      const existing = new Set(
        (this.collaborators || []).map((c) => String(c.username || c.user || "").toLowerCase())
      );
      return (this.collaboratorCandidates || []).filter(
        (u) => u && u.username && !existing.has(String(u.username).toLowerCase())
      );
    },

    syncSelectedCandidate() {
      const avail = this.availableCandidates();
      if (!avail.length) {
        this.selectedCandidateUsername = "";
        return;
      }
      const curLow = String(this.selectedCandidateUsername || "").toLowerCase();
      if (!curLow || !avail.some((u) => String(u.username).toLowerCase() === curLow)) {
        this.selectedCandidateUsername = avail[0].username;
      }
    },

    syncCollaboratorsHiddenInput() {
      const colEl = this.getCollaboratorsInput();
      if (colEl) {
        colEl.value = JSON.stringify(this.collaborators || []);
      }
    },

    addCollaborator() {
      const uname = String(this.selectedCandidateUsername || "").trim();
      if (!uname) return;
      const cand = (this.collaboratorCandidates || []).find(
        (u) => String(u.username || "").toLowerCase() === uname.toLowerCase()
      );
      if (!cand) return;
      if (
        (this.collaborators || []).some(
          (c) => String(c.username || c.user || "").toLowerCase() === uname.toLowerCase()
        )
      ) {
        return;
      }
      const lvl = this.selectedCandidateLevel === "viewer" ? "viewer" : "editor";
      this.collaborators.push({
        user_id: cand.user_id,
        username: cand.username,
        display_name: cand.display_name || cand.username,
        access_level: lvl,
      });
      this.syncCollaboratorsHiddenInput();
      this.syncSelectedCandidate();
      this.updateDirtyState();
      this.persistDraft();
    },

    updateCollaboratorLevel(username, rawLevel) {
      const norm = rawLevel === "viewer" ? "viewer" : "editor";
      const low = String(username || "").toLowerCase();
      this.collaborators = (this.collaborators || []).map((c) =>
        String(c.username || c.user || "").toLowerCase() === low
          ? Object.assign({}, c, { access_level: norm })
          : c
      );
      this.syncCollaboratorsHiddenInput();
      this.updateDirtyState();
      this.persistDraft();
    },

    removeCollaborator(username) {
      const low = String(username || "").toLowerCase();
      this.collaborators = (this.collaborators || []).filter(
        (c) => String(c.username || c.user || "").toLowerCase() !== low
      );
      this.syncCollaboratorsHiddenInput();
      this.syncSelectedCandidate();
      this.updateDirtyState();
      this.persistDraft();
    },

    linkedProjectsWithAccess() {
      void this.linkedProjectTokensVersion;
      const ids = [];
      const seen = new Set();
      const pushId = (raw) => {
        const s = String(raw || "").trim();
        if (/^\d+$/.test(s)) {
          const n = String(parseInt(s, 10));
          if (!seen.has(n)) {
            seen.add(n);
            ids.push(n);
          }
        }
      };

      const linkedProjectsEl =
        (this.$refs && this.$refs.linkedProjectsInput) ||
        (document && typeof document.querySelector === "function"
          ? document.querySelector('#wiki-editor-form input[name="linked_project_ids"]')
          : null);
      if (linkedProjectsEl && linkedProjectsEl.value) {
        String(linkedProjectsEl.value)
          .split(",")
          .forEach((p) => pushId(p));
      }

      const ta = this.getTextarea();
      const bodyText = ta && typeof ta.value === "string" ? ta.value : "";
      if (bodyText) {
        const re = /\[\[\s*(?:project|proj)\s*:\s*(\d+)(?:\s*\|[^\]]*)?\]\]/gi;
        let m = null;
        while ((m = re.exec(bodyText)) !== null) {
          pushId(m[1]);
        }
      }

      const out = [];
      for (const pid of ids) {
        const entry = this.projectsAccessMap && this.projectsAccessMap[pid];
        if (entry) {
          out.push(entry);
        } else {
          out.push({ id: parseInt(pid, 10), name: "Project #" + pid, members: [] });
        }
      }
      return out;
    },

    readCurrentFields() {
      const titleEl = this.getTitleInput();
      const catEl = this.getCategorySelect();
      const slugEl = this.getSlugInput();
      const tagsEl = this.getTagsInput();
      const sourcesEl = this.getSourcesInput();
      const bodyEl = this.getTextarea();
      const out = {
        title: titleEl ? String(titleEl.value || "") : "",
        category: catEl ? String(catEl.value || "") : "",
        slug: slugEl ? String(slugEl.value || "") : "",
        tags: tagsEl ? String(tagsEl.value || "") : "",
        sources: sourcesEl ? String(sourcesEl.value || "") : "",
        content: bodyEl ? String(bodyEl.value || "") : "",
      };
      if (this._hasAccessDom) {
        out.visibility = this.visibility || "public";
        out.collaboratorsJson = JSON.stringify(this.collaborators || []);
      }
      return out;
    },

    applyFields(state) {
      if (!state || typeof state !== "object") return;
      const titleEl = this.getTitleInput();
      const catEl = this.getCategorySelect();
      const slugEl = this.getSlugInput();
      const tagsEl = this.getTagsInput();
      const sourcesEl = this.getSourcesInput();
      const bodyEl = this.getTextarea();

      if (titleEl && typeof state.title === "string") titleEl.value = state.title;
      if (catEl && typeof state.category === "string" && state.category) {
        if (!catEl.options || Array.from(catEl.options).some((o) => o.value === state.category)) {
          catEl.value = state.category;
        }
      }
      if (slugEl && typeof state.slug === "string") slugEl.value = state.slug;
      if (tagsEl && typeof state.tags === "string") tagsEl.value = state.tags;
      if (sourcesEl && typeof state.sources === "string") sourcesEl.value = state.sources;
      if (bodyEl && typeof state.content === "string") bodyEl.value = state.content;
      if (this._hasAccessDom) {
        if (typeof state.visibility === "string" && state.visibility) {
          this.visibility =
            state.visibility === "shared" || state.visibility === "private"
              ? state.visibility
              : "public";
          const visEl = this.getVisibilityInput();
          if (visEl) visEl.value = this.visibility;
        }
        if (typeof state.collaboratorsJson === "string") {
          try {
            const parsedCollabs = JSON.parse(state.collaboratorsJson);
            if (Array.isArray(parsedCollabs)) {
              this.collaborators = parsedCollabs;
              this.syncCollaboratorsHiddenInput();
              this.syncSelectedCandidate();
            }
          } catch (_e) {}
        }
      }
    },

    fieldsDifferFromInitial(candidate) {
      const base = this.initialState;
      if (!base || !candidate) return false;
      const coreDiff =
        candidate.title !== base.title ||
        candidate.category !== base.category ||
        candidate.slug !== base.slug ||
        candidate.tags !== base.tags ||
        candidate.sources !== base.sources ||
        candidate.content !== base.content;
      if (coreDiff) return true;
      if (this._hasAccessDom) {
        return (
          candidate.visibility !== base.visibility ||
          candidate.collaboratorsJson !== base.collaboratorsJson
        );
      }
      return false;
    },

    updateDirtyState() {
      if (!this.initialState) {
        this.initialState = this.readCurrentFields();
      }
      const cur = this.readCurrentFields();
      this.isDirty = this.fieldsDifferFromInitial(cur);
      return this.isDirty;
    },

    onEditorFormInput(_ev) {
      this.linkedProjectTokensVersion += 1;
      this.updateDirtyState();
    },

    persistDraft() {
      const dirty = this.updateDirtyState();
      if (!this.draftKey) return false;
      const store = getBeakerStorage();
      if (!store) return false;
      if (!dirty) {
        if (!this.draftRestored) {
          try {
            store.removeItem(this.draftKey);
          } catch (_e) {}
        }
        return false;
      }
      const cur = this.readCurrentFields();
      const payload = {
        title: cur.title,
        category: cur.category,
        slug: cur.slug,
        tags: cur.tags,
        sources: cur.sources,
        content: cur.content,
        savedAt: new Date().toISOString(),
      };
      if (this._hasAccessDom) {
        payload.visibility = cur.visibility;
        payload.collaboratorsJson = cur.collaboratorsJson;
      }
      try {
        store.setItem(this.draftKey, JSON.stringify(payload));
        return true;
      } catch (_e) {
        return false;
      }
    },

    clearDraft() {
      if (!this.draftKey) return;
      const store = getBeakerStorage();
      if (!store) return;
      try {
        store.removeItem(this.draftKey);
      } catch (_e) {}
    },

    restoreDraftIfPresent() {
      if (!this.draftKey) return false;
      const store = getBeakerStorage();
      if (!store) return false;
      let raw = null;
      try {
        raw = store.getItem(this.draftKey);
      } catch (_e) {
        return false;
      }
      if (!raw) return false;
      let parsed = null;
      try {
        parsed = JSON.parse(raw);
      } catch (_e) {
        return false;
      }
      if (!parsed || typeof parsed !== "object") return false;
      const base = this.initialState || this.readCurrentFields();
      const merged = {
        title: typeof parsed.title === "string" ? parsed.title : base.title,
        category: typeof parsed.category === "string" && parsed.category ? parsed.category : base.category,
        slug: typeof parsed.slug === "string" ? parsed.slug : base.slug,
        tags: typeof parsed.tags === "string" ? parsed.tags : base.tags,
        sources: typeof parsed.sources === "string" ? parsed.sources : base.sources,
        content: typeof parsed.content === "string" ? parsed.content : base.content,
      };
      if (this._hasAccessDom) {
        merged.visibility =
          typeof parsed.visibility === "string" && parsed.visibility
            ? parsed.visibility
            : base.visibility;
        merged.collaboratorsJson =
          typeof parsed.collaboratorsJson === "string"
            ? parsed.collaboratorsJson
            : base.collaboratorsJson;
      }
      if (!this.fieldsDifferFromInitial(merged)) {
        this.clearDraft();
        return false;
      }
      this.applyFields(merged);
      this.draftRestored = true;
      this.isDirty = true;
      return true;
    },

    discardDraft() {
      this.clearDraft();
      if (this.initialState) {
        this.applyFields(this.initialState);
      }
      this.draftRestored = false;
      this.isDirty = false;
      this.refreshPreview();
    },

    onCancelEdit(_ev) {
      this.allowUnload = true;
      this.clearDraft();
      this.draftRestored = false;
      this.isDirty = false;
    },

    onEditorSubmit(_ev) {
      this.allowUnload = true;
      const cur = this.readCurrentFields();
      if (cur.title.trim().length > 0) {
        this.clearDraft();
        this.draftRestored = false;
        this.isDirty = false;
      }
    },

    openCategoryModal() {
      this.categoryModalOpen = !this.categoryModalOpen;
      this.newCatError = "";
      if (this.categoryModalOpen) {
        this.$nextTick(() => {
          if (this.$refs && this.$refs.newCatDeInput) {
            this.$refs.newCatDeInput.focus();
          }
        });
      }
    },

    async submitNewCategory() {
      if (this.newCatSaving) return;
      const de = (this.newCatNameDe || "").trim();
      const en = (this.newCatNameEn || "").trim();
      const selectEl = this.getCategorySelect();
      const emptyMsg =
        (selectEl && selectEl.dataset && selectEl.dataset.errEmpty) ||
        "Please enter at least one category name (DE or EN).";
      const failMsg =
        (selectEl && selectEl.dataset && selectEl.dataset.errFailed) ||
        "Could not create wiki category.";

      if (!de && !en) {
        this.newCatError = emptyMsg;
        return;
      }

      const fetchFn = getBeakerFetch();
      if (!fetchFn) return;

      this.newCatSaving = true;
      this.newCatError = "";
      try {
        const resp = await fetchFn("/wiki/categories", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            Accept: "application/json",
          },
          body: JSON.stringify({ name_de: de, name_en: en }),
        });
        let data = null;
        try {
          data = await resp.json();
        } catch (_parseErr) {}

        if (!resp.ok || !data || !data.category) {
          this.newCatError = (data && data.detail) || failMsg;
          return;
        }

        const cat = data.category;
        if (selectEl) {
          let opt = Array.from(selectEl.options || []).find((o) => o.value === cat.slug);
          if (!opt) {
            opt = document.createElement("option");
            opt.value = cat.slug;
            opt.textContent = cat.display_name || cat.name_de || cat.name_en || cat.slug;
            selectEl.appendChild(opt);
          } else {
            opt.textContent = cat.display_name || cat.name_de || cat.name_en || cat.slug;
          }
          selectEl.value = cat.slug;
          if (typeof Event === "function" && typeof selectEl.dispatchEvent === "function") {
            selectEl.dispatchEvent(new Event("change", { bubbles: true }));
          }
        }
        this.updateDirtyState();
        this.persistDraft();
        this.newCatNameDe = "";
        this.newCatNameEn = "";
        this.categoryModalOpen = false;
        if (selectEl && typeof selectEl.focus === "function") {
          selectEl.focus();
        }
      } catch (_err) {
        this.newCatError = failMsg;
      } finally {
        this.newCatSaving = false;
      }
    },

    init() {
      const root = this.getRootEl();
      const origAttr =
        root && typeof root.getAttribute === "function"
          ? String(root.getAttribute("data-original-slug") || "").trim()
          : "";
      const draftAttr =
        root && typeof root.getAttribute === "function"
          ? String(root.getAttribute("data-draft-slug") || "").trim()
          : "";
      const returnAttr =
        root && typeof root.getAttribute === "function"
          ? String(root.getAttribute("data-return-to") || "").trim()
          : "";

      const origInput =
        document && typeof document.querySelector === "function"
          ? document.querySelector('#wiki-editor-form input[name="original_slug"]')
          : null;
      const returnInput =
        document && typeof document.querySelector === "function"
          ? document.querySelector('#wiki-editor-form input[name="return_to"]')
          : null;

      this.originalSlug = origAttr || (origInput ? String(origInput.value || "").trim() : "");
      this.returnTo = returnAttr || (returnInput ? String(returnInput.value || "").trim() : "");
      const resolvedDraftSlug = draftAttr || this.originalSlug || "new";
      this.draftKey = "beaker:wiki:draft:" + resolvedDraftSlug;

      const accessDataEl =
        document && typeof document.getElementById === "function"
          ? document.getElementById("wiki-editor-access-data")
          : null;
      if (accessDataEl && typeof accessDataEl.textContent === "string") {
        this._hasAccessDom = true;
        try {
          const accessPayload = JSON.parse(accessDataEl.textContent);
          if (accessPayload && typeof accessPayload === "object") {
            const v = String(accessPayload.visibility || "public").toLowerCase();
            this.visibility = v === "shared" || v === "private" ? v : "public";
            this.collaborators = Array.isArray(accessPayload.collaborators)
              ? accessPayload.collaborators
              : [];
            this.collaboratorCandidates = Array.isArray(accessPayload.candidates)
              ? accessPayload.candidates
              : [];
            this.projectsAccessMap =
              accessPayload.projects && typeof accessPayload.projects === "object"
                ? accessPayload.projects
                : {};
            this.syncCollaboratorsHiddenInput();
            this.syncSelectedCandidate();
          }
        } catch (_e) {}
      }

      this.initialState = this.readCurrentFields();
      const restored = this.restoreDraftIfPresent();

      this._beforeUnloadHandler = (ev) => {
        if (this.isDirty && !this.allowUnload) {
          this.persistDraft();
          if (ev && typeof ev.preventDefault === "function") {
            ev.preventDefault();
          }
          if (ev) {
            ev.returnValue = "";
          }
          return "";
        }
      };
      if (window && typeof window.addEventListener === "function") {
        window.addEventListener("beforeunload", this._beforeUnloadHandler);
      }

      const runPostInit = () => {
        const ta = this.getTextarea();
        if (ta) {
          window.attachBeakerMarkdownInputGuards(ta);
          if (restored || (ta.value && ta.value.trim().length > 0)) {
            this.refreshPreview();
          }
        }
      };
      if (typeof this.$nextTick === "function") {
        this.$nextTick(runPostInit);
      } else {
        runPostInit();
      }
    },

    getTextarea() {
      return (this.$refs && this.$refs.mdTextarea) || document.getElementById("wiki-markdown-textarea");
    },

    getPreviewTarget() {
      return (this.$refs && this.$refs.previewTarget) || document.getElementById("wiki-live-preview-body");
    },

    setViewMode(mode) {
      this.viewMode = mode;
      if (mode !== "editor") {
        if (this.previewTimer) {
          clearTimeout(this.previewTimer);
          this.previewTimer = null;
        }
        if (typeof this.$nextTick === "function") {
          this.$nextTick(() => {
            this.refreshPreview();
          });
        } else {
          this.refreshPreview();
        }
      }
    },

    onTextareaKeydown(ev) {
      const ta = this.getTextarea();
      if (!ta) return;
      window.handleBeakerMarkdownKeydown(ev, ta, () => {
        this.updateDirtyState();
        this.persistDraft();
        this.schedulePreview(120);
      });
    },

    onTextareaInput(ev) {
      const ta = this.getTextarea();
      if (ta) {
        window.handleBeakerMarkdownInput(ev, ta);
      }
      this.updateDirtyState();
      this.schedulePreview(150);
    },

    formatMissingSaveLabel() {
      const dlg = this.$refs && this.$refs.missingLinkDialog;
      const tpl =
        (dlg && dlg.dataset && dlg.dataset.saveCreateTpl) ||
        (typeof window.beakerT === "function"
          ? window.beakerT("wiki.missing_link_save_and_create")
          : "") ||
        'Speichern & „{label}“ anlegen';
      const lbl = this.pendingMissingLabel || this.pendingMissingSlug || "";
      if (tpl === "wiki.missing_link_save_and_create") {
        return `Speichern & „${lbl}“ anlegen`;
      }
      return tpl.replace("{label}", lbl);
    },

    onPreviewClick(ev) {
      if (!ev || !ev.target || typeof ev.target.closest !== "function") return;
      const link = ev.target.closest("a[data-missing-slug]");
      if (!link) return;
      if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      if (typeof ev.button === "number" && ev.button !== 0) return;

      const missingSlug = String(link.getAttribute("data-missing-slug") || "").trim();
      if (!missingSlug) return;
      const fallbackText = String(link.textContent || "").replace(/\s*\+\s*$/, "").trim();
      const missingLabel = String(
        link.getAttribute("data-missing-label") || fallbackText || missingSlug
      ).trim();

      ev.preventDefault();
      this.updateDirtyState();

      if (!this.isDirty) {
        const retSlug = this.originalSlug || this.returnTo || "";
        const targetUrl = window.buildBeakerMissingWikiNewUrl(missingSlug, missingLabel, retSlug);
        this.allowUnload = true;
        if (window && window.location) {
          if (typeof window.location.assign === "function") {
            window.location.assign(targetUrl);
          } else {
            window.location.href = targetUrl;
          }
        }
        return;
      }

      this.pendingMissingSlug = missingSlug;
      this.pendingMissingLabel = missingLabel;
      this.missingLinkSaveError = "";
      this.missingLinkDialogOpen = true;
    },

    async saveAndCreateMissingLink() {
      if (this.missingLinkSaving || !this.pendingMissingSlug) return;
      const dlg = this.$refs && this.$refs.missingLinkDialog;
      const emptyTitleMsg =
        (dlg && dlg.dataset && dlg.dataset.errEmptyTitle) ||
        "Bitte gib einen Titel für die Notiz ein.";
      const saveFailedMsg =
        (dlg && dlg.dataset && dlg.dataset.errSaveFailed) ||
        "Notiz konnte nicht gespeichert werden.";

      const cur = this.readCurrentFields();
      if (!cur.title.trim()) {
        this.missingLinkSaveError = emptyTitleMsg;
        return;
      }

      const fetchFn = getBeakerFetch();
      if (!fetchFn) return;

      const linkedItemsEl =
        (this.$refs && this.$refs.linkedItemsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_item_ids"]')
          : null);
      const linkedProjectsEl =
        (this.$refs && this.$refs.linkedProjectsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_project_ids"]')
          : null);
      const linkedLocationsEl =
        (this.$refs && this.$refs.linkedLocationsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_location_ids"]')
          : null);

      const formEl = this.getFormEl();
      const actionUrl =
        (formEl && typeof formEl.getAttribute === "function" && formEl.getAttribute("action")) ||
        (this.originalSlug ? "/wiki/save" : "/wiki/new");

      const formPairs = [
        ["original_slug", this.originalSlug || ""],
        ["title", cur.title],
        ["page_type", cur.category || "general"],
        ["slug", cur.slug],
        ["tags", cur.tags],
        ["sources", cur.sources],
        ["linked_item_ids", linkedItemsEl ? linkedItemsEl.value || "" : ""],
        ["linked_project_ids", linkedProjectsEl ? linkedProjectsEl.value || "" : ""],
        ["linked_location_ids", linkedLocationsEl ? linkedLocationsEl.value || "" : ""],
        ["body", cur.content],
      ];
      if (this._hasAccessDom) {
        formPairs.push(["visibility", cur.visibility || "public"]);
        formPairs.push(["collaborators_json", cur.collaboratorsJson || "[]"]);
      }
      const encodedBody = encodeBeakerFormPairs(formPairs);

      this.missingLinkSaving = true;
      this.missingLinkSaveError = "";
      try {
        const resp = await fetchFn(actionUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            Accept: "application/json",
          },
          body: encodedBody,
        });
        let data = null;
        try {
          data = await resp.json();
        } catch (_e) {}

        if (!resp || !resp.ok || !data || !data.ok || !data.slug) {
          this.missingLinkSaveError =
            data && data.error === "empty_title" ? emptyTitleMsg : saveFailedMsg;
          return;
        }

        const savedSlug = String(data.slug).trim();
        const targetUrl = window.buildBeakerMissingWikiNewUrl(
          this.pendingMissingSlug,
          this.pendingMissingLabel,
          savedSlug
        );
        this.clearDraft();
        this.draftRestored = false;
        this.isDirty = false;
        this.allowUnload = true;
        this.missingLinkDialogOpen = false;

        if (window && window.location) {
          if (typeof window.location.assign === "function") {
            window.location.assign(targetUrl);
          } else {
            window.location.href = targetUrl;
          }
        }
      } catch (_err) {
        this.missingLinkSaveError = saveFailedMsg;
      } finally {
        this.missingLinkSaving = false;
      }
    },

    openMissingLinkInNewTab() {
      if (!this.pendingMissingSlug) return;
      const targetUrl = window.buildBeakerMissingWikiNewUrl(
        this.pendingMissingSlug,
        this.pendingMissingLabel,
        ""
      );
      if (window && typeof window.open === "function") {
        window.open(targetUrl, "_blank", "noopener");
      }
      this.missingLinkDialogOpen = false;
      this.missingLinkSaveError = "";
    },

    closeMissingLinkDialog() {
      if (this.missingLinkSaving) return;
      this.missingLinkDialogOpen = false;
      this.missingLinkSaveError = "";
    },

    async fetchEntities() {
      const fetchFn = getBeakerFetch();
      if (!fetchFn) return;
      this.inserterLoading = true;
      try {
        const resp = await fetchFn(
          "/api/wiki/entities?kind=" +
            encodeURIComponent(this.inserterKind) +
            "&q=" +
            encodeURIComponent(this.inserterQuery)
        );
        if (resp.ok) {
          const data = await resp.json();
          this.inserterResults = data.results || [];
        }
      } catch (_e) {
        this.inserterResults = [];
      } finally {
        this.inserterLoading = false;
      }
    },

    openInserter(kind) {
      this.inserterKind = kind;
      this.inserterOpen = true;
      this.inserterQuery = "";
      this.fetchEntities();
      if (typeof this.$nextTick === "function") {
        this.$nextTick(() => {
          if (this.$refs && this.$refs.entitySearchInput) {
            this.$refs.entitySearchInput.focus();
          }
        });
      }
    },

    wrapSelection(before, after, placeholder) {
      const ta = this.getTextarea();
      if (!ta) return;
      const start = ta.selectionStart || 0;
      const end = ta.selectionEnd || 0;
      const selected = ta.value.substring(start, end) || placeholder || "";
      const replacement = before + selected + after;
      ta.setRangeText(replacement, start, end, "select");
      if (typeof ta.focus === "function") ta.focus();
      ta.setSelectionRange(start + before.length, start + before.length + selected.length);
      this.updateDirtyState();
      this.persistDraft();
      this.refreshPreview();
    },

    insertBlock(snippet) {
      const ta = this.getTextarea();
      if (!ta) return;
      const pos = ta.selectionStart || 0;
      const end = ta.selectionEnd || pos;
      const prefix = pos > 0 && ta.value[pos - 1] !== "\n" ? "\n" : "";
      const text = prefix + snippet;
      ta.setRangeText(text, pos, end, "end");
      if (typeof ta.focus === "function") ta.focus();
      this.updateDirtyState();
      this.persistDraft();
      this.refreshPreview();
    },

    insertCodeBlock() {
      const ta = this.getTextarea();
      if (!ta) return;
      const start = ta.selectionStart || 0;
      const end = ta.selectionEnd || start;
      const selected = ta.value.substring(start, end);
      const prefix = start > 0 && ta.value[start - 1] !== "\n" ? "\n" : "";
      const suffix = end < ta.value.length && ta.value[end] !== "\n" ? "\n" : "";
      const openFence = prefix + "```\n";
      const closeFence = "\n```" + suffix;
      ta.setRangeText(openFence + selected + closeFence, start, end, "end");
      if (typeof ta.focus === "function") ta.focus();
      const innerStart = start + openFence.length;
      ta.setSelectionRange(innerStart, innerStart + selected.length);
      this.updateDirtyState();
      this.persistDraft();
      this.refreshPreview();
    },

    insertToken(token) {
      const ta = this.getTextarea();
      if (!ta) return;
      const pos = ta.selectionStart || 0;
      const end = ta.selectionEnd || pos;
      ta.setRangeText(token, pos, end, "end");
      this.inserterOpen = false;
      if (typeof ta.focus === "function") ta.focus();
      this.updateDirtyState();
      this.persistDraft();
      this.refreshPreview();
    },

    schedulePreview(delayMs = 150) {
      if (this.previewTimer) clearTimeout(this.previewTimer);
      this.previewTimer = setTimeout(() => {
        this.previewTimer = null;
        this.refreshPreview();
      }, delayMs);
    },

    async refreshPreview() {
      const ta = this.getTextarea();
      const target = this.getPreviewTarget();
      if (!ta || !target) return;

      if (this.previewTimer) {
        clearTimeout(this.previewTimer);
        this.previewTimer = null;
      }
      if (this.previewAbort) {
        try {
          this.previewAbort.abort();
        } catch (_e) {}
      }
      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      this.previewAbort = controller;
      const seq = ++this.previewSeq;

      const linkedItemsEl =
        (this.$refs && this.$refs.linkedItemsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_item_ids"]')
          : null);
      const linkedProjectsEl =
        (this.$refs && this.$refs.linkedProjectsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_project_ids"]')
          : null);
      const linkedLocationsEl =
        (this.$refs && this.$refs.linkedLocationsInput) ||
        (document && document.querySelector
          ? document.querySelector('#wiki-editor-form input[name="linked_location_ids"]')
          : null);

      try {
        const resp = await postBeakerWikiPreview(
          {
            body: ta.value,
            linkedItemIds: linkedItemsEl ? linkedItemsEl.value : "",
            linkedProjectIds: linkedProjectsEl ? linkedProjectsEl.value : "",
            linkedLocationIds: linkedLocationsEl ? linkedLocationsEl.value : "",
          },
          controller ? controller.signal : undefined
        );
        if (!resp || !resp.ok || seq !== this.previewSeq) return;
        const html = await resp.text();
        if (seq !== this.previewSeq) return;
        target.innerHTML = html;
        if (window.htmx) window.htmx.process(target);
      } catch (_err) {}
    },
  }));

  Alpine.data("wikiReader", (linkedItemIds = "", linkedProjectIds = "", linkedLocationIds = "", pageSlug = "") => ({
      readerMode: "read",
      inlineViewMode: "editor",
      actionsMenuOpen: false,
      visibilityMenuOpen: false,
      categoryModalOpen: false,
      newCatNameDe: "",
      newCatNameEn: "",
      newCatSaving: false,
      newCatError: "",
      inlinePreviewTimer: null,
      inlinePreviewAbort: null,
      inlinePreviewSeq: 0,
      linkedItemIds: String(linkedItemIds || ""),
      linkedProjectIds: String(linkedProjectIds || ""),
      linkedLocationIds: String(linkedLocationIds || ""),
      pageSlug: String(pageSlug || ""),
      isDirty: false,
      allowUnload: false,
      inlineInitialState: null,
      missingLinkDialogOpen: false,
      pendingMissingSlug: "",
      pendingMissingLabel: "",
      missingLinkSaving: false,
      missingLinkSaveError: "",
      visibility: "public",
      collaborators: [],
      collaboratorCandidates: [],
      projectsAccessMap: {},
      selectedCandidateUsername: "",
      selectedCandidateLevel: "editor",
      linkedProjectTokensVersion: 0,
      _hasInlineAccessDom: false,

      getInlineForm() {
        return (
          (this.$refs && this.$refs.inlineEditForm) ||
          (document && document.querySelector
            ? document.querySelector('[data-testid="wiki-inline-edit-form"]')
            : null)
        );
      },

      getInlineVisibilityInput() {
        const form = this.getInlineForm();
        return (
          (this.$refs && this.$refs.inlineVisibilityInput) ||
          (form && form.querySelector ? form.querySelector('input[name="visibility"]') : null)
        );
      },

      getInlineCollaboratorsInput() {
        const form = this.getInlineForm();
        return (
          (this.$refs && this.$refs.inlineCollaboratorsInput) ||
          (form && form.querySelector
            ? form.querySelector('input[name="collaborators_json"]')
            : null)
        );
      },

      setVisibility(mode) {
        const norm = mode === "shared" || mode === "private" ? mode : "public";
        this.visibility = norm;
        this.visibilityMenuOpen = false;
        const visEl = this.getInlineVisibilityInput();
        if (visEl) visEl.value = norm;
        this.updateInlineDirtyState();
      },

      availableCandidates() {
        const existing = new Set(
          (this.collaborators || []).map((c) => String(c.username || c.user || "").toLowerCase())
        );
        return (this.collaboratorCandidates || []).filter(
          (u) => u && u.username && !existing.has(String(u.username).toLowerCase())
        );
      },

      syncSelectedCandidate() {
        const avail = this.availableCandidates();
        if (!avail.length) {
          this.selectedCandidateUsername = "";
          return;
        }
        const curLow = String(this.selectedCandidateUsername || "").toLowerCase();
        if (!curLow || !avail.some((u) => String(u.username).toLowerCase() === curLow)) {
          this.selectedCandidateUsername = avail[0].username;
        }
      },

      syncCollaboratorsHiddenInput() {
        const colEl = this.getInlineCollaboratorsInput();
        if (colEl) {
          colEl.value = JSON.stringify(this.collaborators || []);
        }
      },

      addCollaborator() {
        const uname = String(this.selectedCandidateUsername || "").trim();
        if (!uname) return;
        const cand = (this.collaboratorCandidates || []).find(
          (u) => String(u.username || "").toLowerCase() === uname.toLowerCase()
        );
        if (!cand) return;
        if (
          (this.collaborators || []).some(
            (c) => String(c.username || c.user || "").toLowerCase() === uname.toLowerCase()
          )
        ) {
          return;
        }
        const lvl = this.selectedCandidateLevel === "viewer" ? "viewer" : "editor";
        this.collaborators.push({
          user_id: cand.user_id,
          username: cand.username,
          display_name: cand.display_name || cand.username,
          access_level: lvl,
        });
        this.syncCollaboratorsHiddenInput();
        this.syncSelectedCandidate();
        this.updateInlineDirtyState();
      },

      updateCollaboratorLevel(username, rawLevel) {
        const norm = rawLevel === "viewer" ? "viewer" : "editor";
        const low = String(username || "").toLowerCase();
        this.collaborators = (this.collaborators || []).map((c) =>
          String(c.username || c.user || "").toLowerCase() === low
            ? Object.assign({}, c, { access_level: norm })
            : c
        );
        this.syncCollaboratorsHiddenInput();
        this.updateInlineDirtyState();
      },

      removeCollaborator(username) {
        const low = String(username || "").toLowerCase();
        this.collaborators = (this.collaborators || []).filter(
          (c) => String(c.username || c.user || "").toLowerCase() !== low
        );
        this.syncCollaboratorsHiddenInput();
        this.syncSelectedCandidate();
        this.updateInlineDirtyState();
      },

      linkedProjectsWithAccess() {
        void this.linkedProjectTokensVersion;
        const ids = [];
        const seen = new Set();
        const pushId = (raw) => {
          const s = String(raw || "").trim();
          if (/^\d+$/.test(s)) {
            const n = String(parseInt(s, 10));
            if (!seen.has(n)) {
              seen.add(n);
              ids.push(n);
            }
          }
        };
        if (this.linkedProjectIds) {
          String(this.linkedProjectIds)
            .split(",")
            .forEach((p) => pushId(p));
        }
        const ta = this.getInlineTextarea();
        const bodyText = ta && typeof ta.value === "string" ? ta.value : "";
        if (bodyText) {
          const re = /\[\[\s*(?:project|proj)\s*:\s*(\d+)(?:\s*\|[^\]]*)?\]\]/gi;
          let m = null;
          while ((m = re.exec(bodyText)) !== null) {
            pushId(m[1]);
          }
        }
        const out = [];
        for (const pid of ids) {
          const entry = this.projectsAccessMap && this.projectsAccessMap[pid];
          if (entry) {
            out.push(entry);
          } else {
            out.push({ id: parseInt(pid, 10), name: "Project #" + pid, members: [] });
          }
        }
        return out;
      },

      openVisibilityAndCollaborators() {
        this.actionsMenuOpen = false;
        this.readerMode = "edit";
        const alreadyShared = this.visibility === "shared";
        this.visibilityMenuOpen = !alreadyShared;
        const focusControl = () => {
          if (
            alreadyShared &&
            this.$refs &&
            this.$refs.collabUserSelect &&
            !this.$refs.collabUserSelect.disabled &&
            typeof this.$refs.collabUserSelect.focus === "function"
          ) {
            this.$refs.collabUserSelect.focus();
          } else if (
            this.$refs &&
            this.$refs.visibilityDropdownBtn &&
            typeof this.$refs.visibilityDropdownBtn.focus === "function"
          ) {
            this.$refs.visibilityDropdownBtn.focus();
          }
        };
        if (typeof this.$nextTick === "function") {
          this.$nextTick(focusControl);
        } else {
          focusControl();
        }
      },

      onOpenFullEditor(_ev) {
        this.allowUnload = true;
        if (!this.pageSlug) return;
        const dirty = this.updateInlineDirtyState();
        if (!dirty) return;
        const store = getBeakerStorage();
        if (!store) return;
        const cur = this.readInlineFields();
        const payload = {
          title: cur.title,
          category: cur.category,
          slug: this.pageSlug,
          tags: cur.tags,
          sources: cur.sources,
          content: cur.content,
          visibility: cur.visibility || "public",
          savedAt: new Date().toISOString(),
        };
        if (this._hasInlineAccessDom) {
          payload.collaboratorsJson = cur.collaboratorsJson;
        }
        try {
          store.setItem("beaker:wiki:draft:" + this.pageSlug, JSON.stringify(payload));
        } catch (_e) {}
      },

      readInlineFields() {
        const form = this.getInlineForm();
        const ta = this.getInlineTextarea();
        const titleEl = form && form.querySelector ? form.querySelector('input[name="title"]') : null;
        const catEl =
          (this.$refs && this.$refs.inlineCategorySelect) ||
          (form && form.querySelector ? form.querySelector('select[name="page_type"]') : null);
        const tagsEl = form && form.querySelector ? form.querySelector('input[name="tags"]') : null;
        const sourcesEl =
          form && form.querySelector ? form.querySelector('input[name="sources"]') : null;
        const visEl = this.getInlineVisibilityInput();
        const visVal = this._hasInlineAccessDom
          ? this.visibility || "public"
          : visEl && visEl.value
            ? String(visEl.value)
            : "public";
        return {
          title: titleEl ? String(titleEl.value || "") : "",
          category: catEl ? String(catEl.value || "") : "",
          tags: tagsEl ? String(tagsEl.value || "") : "",
          sources: sourcesEl ? String(sourcesEl.value || "") : "",
          content: ta ? String(ta.value || "") : "",
          visibility: visVal,
          collaboratorsJson: JSON.stringify(this.collaborators || []),
        };
      },

      updateInlineDirtyState() {
        if (!this.inlineInitialState) {
          this.inlineInitialState = this.readInlineFields();
        }
        const cur = this.readInlineFields();
        const base = this.inlineInitialState;
        this.isDirty =
          cur.title !== base.title ||
          cur.category !== base.category ||
          cur.tags !== base.tags ||
          cur.sources !== base.sources ||
          cur.content !== base.content ||
          cur.visibility !== base.visibility ||
          cur.collaboratorsJson !== base.collaboratorsJson;
        return this.isDirty;
      },

      onInlineFormInput() {
        this.linkedProjectTokensVersion += 1;
        this.updateInlineDirtyState();
      },

      onInlineFormSubmit() {
        this.allowUnload = true;
        this.isDirty = false;
      },

      cancelInlineEdit() {
        const base = this.inlineInitialState;
        const form = this.getInlineForm();
        const ta = this.getInlineTextarea();
        if (base && form && form.querySelector) {
          const titleEl = form.querySelector('input[name="title"]');
          const catEl =
            (this.$refs && this.$refs.inlineCategorySelect) ||
            form.querySelector('select[name="page_type"]');
          const tagsEl = form.querySelector('input[name="tags"]');
          if (titleEl) titleEl.value = base.title;
          if (catEl) catEl.value = base.category;
          if (tagsEl) tagsEl.value = base.tags;
          if (ta) ta.value = base.content;
          this.visibility =
            base.visibility === "shared" || base.visibility === "private"
              ? base.visibility
              : "public";
          const visEl = this.getInlineVisibilityInput();
          if (visEl) visEl.value = this.visibility;
          if (typeof base.collaboratorsJson === "string") {
            try {
              const parsed = JSON.parse(base.collaboratorsJson);
              if (Array.isArray(parsed)) {
                this.collaborators = parsed;
                this.syncCollaboratorsHiddenInput();
                this.syncSelectedCandidate();
              }
            } catch (_e) {}
          }
        }
        this.visibilityMenuOpen = false;
        this.isDirty = false;
        this.readerMode = "read";
      },

      formatMissingSaveLabel() {
        const dlg = this.$refs && this.$refs.missingLinkDialog;
        const tpl =
          (dlg && dlg.dataset && dlg.dataset.saveCreateTpl) ||
          'Speichern & „{label}“ anlegen';
        return tpl.replace("{label}", this.pendingMissingLabel || this.pendingMissingSlug || "");
      },

      onInlinePreviewClick(ev) {
        if (!ev || !ev.target || typeof ev.target.closest !== "function") return;
        const link = ev.target.closest("a[data-missing-slug]");
        if (!link) return;
        if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
        if (typeof ev.button === "number" && ev.button !== 0) return;

        const missingSlug = String(link.getAttribute("data-missing-slug") || "").trim();
        if (!missingSlug) return;
        const fallbackText = String(link.textContent || "").replace(/\s*\+\s*$/, "").trim();
        const missingLabel = String(
          link.getAttribute("data-missing-label") || fallbackText || missingSlug
        ).trim();

        ev.preventDefault();
        this.updateInlineDirtyState();

        if (!this.isDirty) {
          const targetUrl = window.buildBeakerMissingWikiNewUrl(
            missingSlug,
            missingLabel,
            this.pageSlug
          );
          this.allowUnload = true;
          if (window && window.location) {
            if (typeof window.location.assign === "function") {
              window.location.assign(targetUrl);
            } else {
              window.location.href = targetUrl;
            }
          }
          return;
        }

        this.pendingMissingSlug = missingSlug;
        this.pendingMissingLabel = missingLabel;
        this.missingLinkSaveError = "";
        this.missingLinkDialogOpen = true;
      },

      async saveAndCreateMissingLink() {
        if (this.missingLinkSaving || !this.pendingMissingSlug) return;
        const dlg = this.$refs && this.$refs.missingLinkDialog;
        const emptyTitleMsg =
          (dlg && dlg.dataset && dlg.dataset.errEmptyTitle) ||
          "Bitte gib einen Titel für die Notiz ein.";
        const saveFailedMsg =
          (dlg && dlg.dataset && dlg.dataset.errSaveFailed) ||
          "Notiz konnte nicht gespeichert werden.";

        const cur = this.readInlineFields();
        if (!cur.title.trim()) {
          this.missingLinkSaveError = emptyTitleMsg;
          return;
        }
        const fetchFn = getBeakerFetch();
        if (!fetchFn) return;

        const pairs = [
          ["original_slug", this.pageSlug],
          ["slug", this.pageSlug],
          ["title", cur.title],
          ["page_type", cur.category || "general"],
          ["visibility", cur.visibility || "public"],
          ["tags", cur.tags],
          ["sources", cur.sources],
          ["linked_item_ids", this.linkedItemIds],
          ["linked_project_ids", this.linkedProjectIds],
          ["linked_location_ids", this.linkedLocationIds],
          ["body", cur.content],
        ];
        if (this._hasInlineAccessDom) {
          pairs.push(["collaborators_json", cur.collaboratorsJson || "[]"]);
        }
        const encodedBody = encodeBeakerFormPairs(pairs);

        this.missingLinkSaving = true;
        this.missingLinkSaveError = "";
        try {
          const resp = await fetchFn("/wiki/save", {
            method: "POST",
            headers: {
              "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
              Accept: "application/json",
            },
            body: encodedBody,
          });
          let data = null;
          try {
            data = await resp.json();
          } catch (_e) {}
          if (!resp || !resp.ok || !data || !data.ok || !data.slug) {
            this.missingLinkSaveError = saveFailedMsg;
            return;
          }
          this.isDirty = false;
          this.allowUnload = true;
          this.missingLinkDialogOpen = false;
          const targetUrl = window.buildBeakerMissingWikiNewUrl(
            this.pendingMissingSlug,
            this.pendingMissingLabel,
            String(data.slug).trim()
          );
          if (window && window.location) {
            if (typeof window.location.assign === "function") {
              window.location.assign(targetUrl);
            } else {
              window.location.href = targetUrl;
            }
          }
        } catch (_err) {
          this.missingLinkSaveError = saveFailedMsg;
        } finally {
          this.missingLinkSaving = false;
        }
      },

      openMissingLinkInNewTab() {
        if (!this.pendingMissingSlug) return;
        const targetUrl = window.buildBeakerMissingWikiNewUrl(
          this.pendingMissingSlug,
          this.pendingMissingLabel,
          ""
        );
        if (window && typeof window.open === "function") {
          window.open(targetUrl, "_blank", "noopener");
        }
        this.missingLinkDialogOpen = false;
        this.missingLinkSaveError = "";
      },

      closeMissingLinkDialog() {
        if (this.missingLinkSaving) return;
        this.missingLinkDialogOpen = false;
        this.missingLinkSaveError = "";
      },

      openCategoryModal() {
        this.categoryModalOpen = !this.categoryModalOpen;
        this.newCatError = "";
        if (this.categoryModalOpen && typeof this.$nextTick === "function") {
          this.$nextTick(() => {
            if (this.$refs && this.$refs.inlineNewCatDeInput) {
              this.$refs.inlineNewCatDeInput.focus();
            }
          });
        }
      },

      async submitNewCategory() {
        if (this.newCatSaving) return;
        const de = (this.newCatNameDe || "").trim();
        const en = (this.newCatNameEn || "").trim();
        const selectEl = this.$refs && this.$refs.inlineCategorySelect;
        const emptyMsg =
          (selectEl && selectEl.dataset && selectEl.dataset.errEmpty) ||
          "Please enter at least one category name (DE or EN).";
        const failMsg =
          (selectEl && selectEl.dataset && selectEl.dataset.errFailed) ||
          "Could not create wiki category.";
        if (!de && !en) {
          this.newCatError = emptyMsg;
          return;
        }
        const fetchFn = getBeakerFetch();
        if (!fetchFn) return;
        this.newCatSaving = true;
        this.newCatError = "";
        try {
          const resp = await fetchFn("/wiki/categories", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ name_de: de, name_en: en }),
          });
          let data = null;
          try {
            data = await resp.json();
          } catch (_e) {}
          if (!resp.ok || !data || !data.category) {
            this.newCatError = (data && data.detail) || failMsg;
            return;
          }
          const cat = data.category;
          if (selectEl) {
            let opt = Array.from(selectEl.options || []).find((o) => o.value === cat.slug);
            if (!opt) {
              opt = document.createElement("option");
              opt.value = cat.slug;
              opt.textContent = cat.display_name || cat.name_de || cat.name_en || cat.slug;
              selectEl.appendChild(opt);
            } else {
              opt.textContent = cat.display_name || cat.name_de || cat.name_en || cat.slug;
            }
            selectEl.value = cat.slug;
          }
          this.updateInlineDirtyState();
          this.newCatNameDe = "";
          this.newCatNameEn = "";
          this.categoryModalOpen = false;
        } catch (_err) {
          this.newCatError = failMsg;
        } finally {
          this.newCatSaving = false;
        }
      },

      init() {
        const form = this.getInlineForm();
        const accessEl =
          (this.$refs && this.$refs.inlineAccessData) ||
          (form && form.querySelector ? form.querySelector(".wiki-reader-access-data") : null);
        if (accessEl && typeof accessEl.textContent === "string") {
          this._hasInlineAccessDom = true;
          try {
            const payload = JSON.parse(accessEl.textContent);
            if (payload && typeof payload === "object") {
              const v = String(payload.visibility || "public").toLowerCase();
              this.visibility = v === "shared" || v === "private" ? v : "public";
              const visEl = this.getInlineVisibilityInput();
              if (visEl) visEl.value = this.visibility;
              this.collaborators = Array.isArray(payload.collaborators)
                ? payload.collaborators
                : [];
              this.collaboratorCandidates = Array.isArray(payload.candidates)
                ? payload.candidates
                : [];
              this.projectsAccessMap =
                payload.projects && typeof payload.projects === "object"
                  ? payload.projects
                  : {};
              this.syncCollaboratorsHiddenInput();
              this.syncSelectedCandidate();
            }
          } catch (_e) {}
        }
        this.inlineInitialState = this.readInlineFields();
        if (window && typeof window.addEventListener === "function") {
          window.addEventListener("beforeunload", (ev) => {
            if (this.readerMode !== "read" && this.isDirty && !this.allowUnload) {
              if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
              if (ev) ev.returnValue = "";
              return "";
            }
          });
        }
        if (typeof this.$nextTick === "function") {
          this.$nextTick(() => {
            const ta = this.getInlineTextarea();
            if (ta) {
              window.attachBeakerMarkdownInputGuards(ta);
            }
          });
        }
      },

      getInlineTextarea() {
        return (
          (this.$refs && this.$refs.inlineMdTextarea) ||
          (document && document.getElementById
            ? document.getElementById("wiki-inline-md-textarea")
            : null)
        );
      },

      getInlinePreviewTarget() {
        return (
          (this.$refs && this.$refs.inlinePreviewTarget) ||
          (document && document.getElementById
            ? document.getElementById("wiki-inline-preview-body")
            : null)
        );
      },

      triggerInlinePreviewRefresh() {
        if (this.inlinePreviewTimer) {
          clearTimeout(this.inlinePreviewTimer);
          this.inlinePreviewTimer = null;
        }
        if (typeof this.$nextTick === "function") {
          this.$nextTick(() => {
            this.refreshInlinePreview();
          });
        } else {
          this.refreshInlinePreview();
        }
      },

      setInlineViewMode(subMode) {
        const norm = subMode === "split" || subMode === "preview" ? subMode : "editor";
        this.inlineViewMode = norm;
        if (norm !== "editor") {
          this.triggerInlinePreviewRefresh();
        }
      },

      setReaderMode(mode) {
        this.visibilityMenuOpen = false;
        if (mode === "split") {
          this.readerMode = "edit";
          this.setInlineViewMode("split");
          return;
        }
        this.readerMode = mode === "edit" ? "edit" : "read";
        if (this.readerMode === "edit" && this.inlineViewMode !== "editor") {
          this.triggerInlinePreviewRefresh();
        }
      },

      onInlineKeydown(ev) {
        const ta = this.getInlineTextarea();
        if (!ta) return;
        window.handleBeakerMarkdownKeydown(ev, ta, () => {
          this.updateInlineDirtyState();
          this.scheduleInlinePreview(120);
        });
      },

      onInlineInput(ev) {
        const ta = this.getInlineTextarea();
        if (ta) {
          window.handleBeakerMarkdownInput(ev, ta);
        }
        this.updateInlineDirtyState();
        this.scheduleInlinePreview(150);
      },

      scheduleInlinePreview(delayMs = 150) {
        if (this.inlinePreviewTimer) clearTimeout(this.inlinePreviewTimer);
        this.inlinePreviewTimer = setTimeout(() => {
          this.inlinePreviewTimer = null;
          this.refreshInlinePreview();
        }, delayMs);
      },

      async refreshInlinePreview() {
        const ta = this.getInlineTextarea();
        const target = this.getInlinePreviewTarget();
        if (!ta || !target) return;

        if (this.inlinePreviewTimer) {
          clearTimeout(this.inlinePreviewTimer);
          this.inlinePreviewTimer = null;
        }
        if (this.inlinePreviewAbort) {
          try {
            this.inlinePreviewAbort.abort();
          } catch (_e) {}
        }
        const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
        this.inlinePreviewAbort = controller;
        const seq = ++this.inlinePreviewSeq;

        try {
          const resp = await postBeakerWikiPreview(
            {
              body: ta.value,
              linkedItemIds: this.linkedItemIds,
              linkedProjectIds: this.linkedProjectIds,
              linkedLocationIds: this.linkedLocationIds,
            },
            controller ? controller.signal : undefined
          );
          if (!resp || !resp.ok || seq !== this.inlinePreviewSeq) return;
          const html = await resp.text();
          if (seq !== this.inlinePreviewSeq) return;
          target.innerHTML = html;
          if (window.htmx) window.htmx.process(target);
        } catch (_err) {}
      },
    }));

  // Automatic Kiosk Idle Revert to 'guest' after KIOSK_AUTO_LOGOUT_SECONDS
  (function initKioskIdleWatcher() {
    if (!document || !document.body || !document.body.getAttribute) return;
    const isActive = document.body.getAttribute("data-kiosk-idle-active") === "true";
    if (!isActive) return;
    const rawSec = Number(document.body.getAttribute("data-kiosk-auto-logout-seconds") || 60);
    const timeoutSec = Math.max(10, Number.isFinite(rawSec) ? rawSec : 60);
    let remaining = timeoutSec;
    let loggingOut = false;

    const renderBadge = () => {
      const badge = document.getElementById("topbar-idle-countdown");
      const userBtn = document.getElementById("topbar-user-menu-btn");
      const warn = remaining < 15;
      if (badge) {
        badge.textContent = `${remaining}s`;
        if (badge.classList) badge.classList.toggle("is-warning", warn);
      }
      if (userBtn && userBtn.classList) {
        userBtn.classList.toggle("is-idle-warning", warn);
      }
    };
    const resetIdle = () => {
      if (!loggingOut) {
        remaining = timeoutSec;
        renderBadge();
      }
    };
    renderBadge();
    ["pointerdown", "keydown", "touchstart"].forEach((ev) => {
      window.addEventListener(ev, resetIdle, { passive: true });
    });
    document.addEventListener("htmx:beforeRequest", resetIdle);

    if (typeof setInterval === "function") {
      setInterval(() => {
        if (loggingOut) return;
        remaining -= 1;
        renderBadge();
        if (remaining <= 0) {
          loggingOut = true;
          let redirectTarget = "/";
          fetch("/api/auth/logout", { method: "POST" })
            .then((r) => (r && typeof r.json === "function" ? r.json() : null))
            .then((data) => {
              if (data && typeof data.redirect === "string" && data.redirect) {
                redirectTarget = data.redirect;
              }
            })
            .catch(() => null)
            .finally(() => {
              if (window.location) {
                if (typeof window.location.assign === "function") {
                  window.location.assign(redirectTarget);
                } else {
                  window.location.href = redirectTarget;
                }
              }
            });
        }
      }, 1000);
    }
  })();

  // -----------------------------------------------------------------------
  // Beaker Workshop Assistant Controller (Shared State for Global Drawer & Workbench Tab)
  // -----------------------------------------------------------------------
  function escapeAssistantHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isSafeAssistantHref(rawUrl) {
    const url = String(rawUrl || "").trim();
    if (!url) return false;
    const cleaned = url.replace(/[\u0000-\u0020\u007f]+/g, "").toLowerCase();
    if (!cleaned || cleaned.startsWith("//")) return false;
    if (
      cleaned.startsWith("http://") ||
      cleaned.startsWith("https://") ||
      cleaned.startsWith("mailto:") ||
      cleaned.startsWith("/") ||
      cleaned.startsWith("#") ||
      cleaned.startsWith("./") ||
      cleaned.startsWith("../")
    ) {
      return true;
    }
    const schemePart = cleaned.split(/[/?#]/)[0];
    return !schemePart.includes(":");
  }

  function formatAssistantEmphasis(escapedText) {
    return escapedText
      .replace(/\*\*\*([^\n]+?)\*\*\*/g, "<strong><em>$1</em></strong>")
      .replace(/\*\*([^\n]+?)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^A-Za-z0-9_])__([^\n]+?)__(?![A-Za-z0-9_])/g, "$1<strong>$2</strong>")
      .replace(/~~([^\n]+?)~~/g, "<del>$1</del>")
      .replace(/\*([^*\n]+?)\*/g, "<em>$1</em>")
      .replace(/(^|[^A-Za-z0-9_])_([^_\n]+?)_(?![A-Za-z0-9_])/g, "$1<em>$2</em>");
  }

  function renderAssistantWikilink(rawInner) {
    const inner = String(rawInner || "").trim();
    if (!inner) return escapeAssistantHtml(`[[${rawInner}]]`);
    const pipeIdx = inner.indexOf("|");
    const targetPart = (pipeIdx >= 0 ? inner.slice(0, pipeIdx) : inner).trim();
    const labelPart = (pipeIdx >= 0 ? inner.slice(pipeIdx + 1) : "").trim();
    const entityMatch = targetPart.match(/^(item|project|location|loc):(\d+)$/i);
    if (entityMatch) {
      const kind = entityMatch[1].toLowerCase();
      const id = entityMatch[2];
      const routePrefix =
        kind === "item" ? "/items/" : kind === "project" ? "/projects/" : "/locations/";
      const lbl = escapeAssistantHtml(labelPart || `${kind}:${id}`);
      return `<a href="${routePrefix}${id}">${lbl}</a>`;
    }
    if (/^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(targetPart) && !targetPart.includes("..")) {
      const slug = targetPart.toLowerCase().replace(/\s+/g, "-");
      const lbl = escapeAssistantHtml(labelPart || targetPart);
      return `<a href="/wiki/${escapeAssistantHtml(slug)}">${lbl}</a>`;
    }
    return escapeAssistantHtml(`[[${inner}]]`);
  }

  function renderAssistantInline(rawLine) {
    const placeholders = [];
    function stash(safeHtml) {
      const idx = placeholders.length;
      placeholders.push(safeHtml);
      return `\u0000PH${idx}\u0000`;
    }

    let work = String(rawLine == null ? "" : rawLine).replace(/\u0000/g, "");

    // 1. Stash inline code spans first so inner symbols/brackets remain literal
    work = work.replace(/(`+)([^`\n]+?)\1/g, (_m, _ticks, code) =>
      stash(`<code class="mono">${escapeAssistantHtml(code)}</code>`)
    );

    // 2. Stash LMWiki [[...]] entity/page links
    work = work.replace(/\[\[([^\[\]\n]+?)\]\]/g, (_m, inner) =>
      stash(renderAssistantWikilink(inner))
    );

    // 3. Stash safe Markdown links [label](url "optional title")
    work = work.replace(
      /\[([^\[\]\n]+?)\]\(([^\s()]+(?:\([^\s()]*\)[^\s()]*)*)(?:\s+"([^"\n]*)")?\)/g,
      (full, rawLabel, rawHref, rawTitle) => {
        const hrefTrimmed = String(rawHref || "").trim();
        if (!isSafeAssistantHref(hrefTrimmed)) {
          return full;
        }
        const safeHref = escapeAssistantHtml(hrefTrimmed);
        const titleAttr = rawTitle ? ` title="${escapeAssistantHtml(rawTitle)}"` : "";
        const extAttrs = /^https?:\/\//i.test(hrefTrimmed)
          ? ' target="_blank" rel="noopener noreferrer"'
          : "";
        const labelHtml = formatAssistantEmphasis(escapeAssistantHtml(rawLabel));
        return stash(`<a href="${safeHref}"${titleAttr}${extAttrs}>${labelHtml}</a>`);
      }
    );

    // 3b. Stash bare http(s):// URLs (after code spans & markdown links are stashed)
    work = work.replace(/\bhttps?:\/\/[^\s<>"'`\]\u0000]+/gi, (rawMatch) => {
      let url = rawMatch;
      let suffix = "";
      const punctMatch = url.match(/([.,;:!?]+)$/);
      if (punctMatch) {
        suffix = punctMatch[1] + suffix;
        url = url.slice(0, -punctMatch[1].length);
      }
      while (url.endsWith(")")) {
        const opens = (url.match(/\(/g) || []).length;
        const closes = (url.match(/\)/g) || []).length;
        if (closes > opens) {
          suffix = ")" + suffix;
          url = url.slice(0, -1);
        } else {
          break;
        }
      }
      const punctAfterParen = url.match(/([.,;:!?]+)$/);
      if (punctAfterParen) {
        suffix = punctAfterParen[1] + suffix;
        url = url.slice(0, -punctAfterParen[1].length);
      }
      if (!url || !isSafeAssistantHref(url)) {
        return rawMatch;
      }
      const safeHref = escapeAssistantHtml(url);
      return stash(`<a href="${safeHref}" target="_blank" rel="noopener noreferrer">${safeHref}</a>`) + suffix;
    });

    // 4. Escape all remaining HTML before applying inline emphasis tags
    work = formatAssistantEmphasis(escapeAssistantHtml(work));

    // 5. Restore stashed HTML fragments in reverse order
    for (let k = placeholders.length - 1; k >= 0; k--) {
      work = work.split(`\u0000PH${k}\u0000`).join(placeholders[k]);
    }
    return work;
  }

  function splitAssistantTableRow(line) {
    let s = String(line || "").trim();
    if (s.startsWith("|")) s = s.slice(1);
    if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
    const cells = [];
    let cur = "";
    let i = 0;
    let tickRun = 0;
    while (i < s.length) {
      const ch = s[i];
      if (ch === "\\" && i + 1 < s.length && (s[i + 1] === "|" || s[i + 1] === "\\" || s[i + 1] === "`")) {
        if (tickRun === 0 && s[i + 1] === "|") {
          cur += "|";
          i += 2;
          continue;
        }
        cur += ch + s[i + 1];
        i += 2;
        continue;
      }
      if (ch === "`") {
        let run = 1;
        while (i + run < s.length && s[i + run] === "`") run++;
        if (tickRun === 0) {
          tickRun = run;
        } else if (tickRun === run) {
          tickRun = 0;
        }
        cur += s.slice(i, i + run);
        i += run;
        continue;
      }
      if (ch === "|" && tickRun === 0) {
        cells.push(cur.trim());
        cur = "";
        i++;
        continue;
      }
      cur += ch;
      i++;
    }
    cells.push(cur.trim());
    return cells;
  }

  function isAssistantTableDivider(line) {
    const s = String(line || "").trim();
    if (!s.includes("|")) return false;
    const cells = splitAssistantTableRow(s);
    if (!cells.length) return false;
    if (!s.startsWith("|") && !s.endsWith("|") && cells.length < 2) return false;
    return cells.every((c) => /^:?-+:?$/.test(c));
  }

  function parseAssistantTableAlignments(dividerLine) {
    return splitAssistantTableRow(dividerLine).map((c) => {
      const left = c.startsWith(":");
      const right = c.endsWith(":");
      if (left && right) return "center";
      if (right) return "right";
      if (left) return "left";
      return "";
    });
  }

  function isAssistantHr(stripped) {
    return /^(-{3,}|\*{3,}|_{3,})$/.test(stripped);
  }

  function matchAssistantListLine(line) {
    const raw = String(line || "");
    if (isAssistantHr(raw.trim())) return null;
    const m = raw.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/);
    if (!m) return null;
    const isOrdered = /^\d+[.)]$/.test(m[2]);
    return {
      indent: m[1].replace(/\t/g, "  ").length,
      isOrdered,
      startNum: isOrdered ? parseInt(m[2], 10) : 1,
      content: m[3],
    };
  }

  function isAssistantBlockBoundary(lines, idx) {
    const line = lines[idx];
    const stripped = line.trim();
    if (!stripped) return true;
    if (/^(`{3,}|~{3,})/.test(stripped)) return true;
    if (stripped.startsWith(">")) return true;
    if (/^#{1,6}(?:\s|$)/.test(stripped)) return true;
    if (isAssistantHr(stripped)) return true;
    if (line.includes("|") && idx + 1 < lines.length && isAssistantTableDivider(lines[idx + 1])) {
      return true;
    }
    return false;
  }

  function parseAssistantList(lines, startIdx, baseIndent) {
    const first = matchAssistantListLine(lines[startIdx]);
    if (!first) return { html: "", nextIdx: startIdx + 1 };
    const listIsOrdered = first.isOrdered;
    const startAttr = listIsOrdered && first.startNum !== 1 ? ` start="${first.startNum}"` : "";
    const tag = listIsOrdered ? "ol" : "ul";
    const items = [];
    let i = startIdx;
    const n = lines.length;

    while (i < n) {
      const m = matchAssistantListLine(lines[i]);
      if (!m || m.indent < baseIndent) break;
      if (m.indent === baseIndent && m.isOrdered !== listIsOrdered) break;
      if (m.indent > baseIndent) {
        const nestedDirect = parseAssistantList(lines, i, m.indent);
        if (items.length > 0) {
          items[items.length - 1] += nestedDirect.html;
        } else {
          items.push(nestedDirect.html);
        }
        i = nestedDirect.nextIdx;
        continue;
      }

      const taskMatch = m.content.match(/^\[([ xX])\](?:\s+(.*))?$/);
      let itemHtml = "";
      if (taskMatch) {
        const checkedAttr = taskMatch[1].toLowerCase() === "x" ? " checked" : "";
        itemHtml = `<input type="checkbox" disabled${checkedAttr}> ${renderAssistantInline(taskMatch[2] || "")}`;
      } else {
        itemHtml = renderAssistantInline(m.content);
      }
      i++;

      while (i < n) {
        const curTrim = lines[i].trim();
        if (!curTrim) {
          if (i + 1 < n && lines[i + 1].trim()) {
            const lookahead = matchAssistantListLine(lines[i + 1]);
            if (
              lookahead &&
              lookahead.indent >= baseIndent &&
              (lookahead.indent > baseIndent || lookahead.isOrdered === listIsOrdered)
            ) {
              i++;
              continue;
            }
          }
          break;
        }
        if (isAssistantBlockBoundary(lines, i)) break;
        const subMatch = matchAssistantListLine(lines[i]);
        if (subMatch) {
          if (subMatch.indent > baseIndent) {
            const subList = parseAssistantList(lines, i, subMatch.indent);
            itemHtml += subList.html;
            i = subList.nextIdx;
            continue;
          }
          break;
        }
        const rawIndent = (lines[i].match(/^(\s*)/)?.[1] || "").replace(/\t/g, "  ").length;
        if (rawIndent > baseIndent) {
          itemHtml += `<br>${renderAssistantInline(curTrim)}`;
          i++;
          continue;
        }
        break;
      }

      items.push(`<li>${itemHtml}</li>`);
    }

    return {
      html: `<${tag}${startAttr}>${items.join("")}</${tag}>`,
      nextIdx: i,
    };
  }

  function renderAssistantMarkdown(rawBody) {
    if (rawBody == null) return "";
    const normalized = String(rawBody).replace(/\r\n?/g, "\n").replace(/\u0000/g, "");
    if (!normalized.trim()) return "";

    const lines = normalized.split("\n");
    const out = [];
    let i = 0;
    const n = lines.length;

    while (i < n) {
      const line = lines[i];
      const stripped = line.trim();

      if (!stripped) {
        i++;
        continue;
      }

      // Fenced code block (``` or ~~~)
      const fenceMatch = stripped.match(/^(`{3,}|~{3,})\s*([^\s`~]*).*$/);
      if (fenceMatch) {
        const fenceSeq = fenceMatch[1];
        const fenceChar = fenceSeq[0];
        const fenceLen = fenceSeq.length;
        const rawLang = (fenceMatch[2] || "").trim();
        const safeLang = /^[A-Za-z0-9_+#.-]+$/.test(rawLang) ? rawLang : "";
        const codeLines = [];
        i++;
        const closeRe = new RegExp(`^\\s*\\${fenceChar}{${fenceLen},}\\s*$`);
        while (i < n && !closeRe.test(lines[i])) {
          codeLines.push(lines[i]);
          i++;
        }
        if (i < n) i++;
        const langAttr = safeLang ? ` data-lang="${escapeAssistantHtml(safeLang)}"` : "";
        out.push(`<pre><code class="mono"${langAttr}>${escapeAssistantHtml(codeLines.join("\n"))}</code></pre>`);
        continue;
      }

      // ATX Heading (# .. ######)
      const headingMatch = stripped.match(/^(#{1,6})(?:\s+(.*?))?$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        const hText = (headingMatch[2] || "").replace(/\s+#+\s*$/, "").trim();
        out.push(`<h${level}>${hText ? renderAssistantInline(hText) : ""}</h${level}>`);
        i++;
        continue;
      }

      // Horizontal rule
      if (isAssistantHr(stripped)) {
        out.push("<hr>");
        i++;
        continue;
      }

      // GFM Table
      if (line.includes("|") && i + 1 < n && isAssistantTableDivider(lines[i + 1])) {
        const headers = splitAssistantTableRow(line);
        const aligns = parseAssistantTableAlignments(lines[i + 1]);
        i += 2;
        const rows = [];
        while (
          i < n &&
          lines[i].trim() &&
          lines[i].includes("|") &&
          !/^\s*(`{3,}|~{3,})/.test(lines[i])
        ) {
          rows.push(splitAssistantTableRow(lines[i]));
          i++;
        }
        const thHtml = headers
          .map((h, colIdx) => {
            const align = aligns[colIdx] ? ` style="text-align: ${aligns[colIdx]};"` : "";
            return `<th${align}>${renderAssistantInline(h)}</th>`;
          })
          .join("");
        const tbodyHtml = rows
          .map((row) => {
            const cells = [];
            for (let colIdx = 0; colIdx < headers.length; colIdx++) {
              const cellVal = colIdx < row.length ? row[colIdx] : "";
              const align = aligns[colIdx] ? ` style="text-align: ${aligns[colIdx]};"` : "";
              cells.push(`<td${align}>${renderAssistantInline(cellVal)}</td>`);
            }
            return `<tr>${cells.join("")}</tr>`;
          })
          .join("");
        out.push(
          `<div class="assistant-table-wrap"><table><thead><tr>${thHtml}</tr></thead><tbody>${tbodyHtml}</tbody></table></div>`
        );
        continue;
      }

      // Blockquote
      if (stripped.startsWith(">")) {
        const qLines = [];
        while (i < n && lines[i].trim().startsWith(">")) {
          qLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i++;
        }
        out.push(`<blockquote>${qLines.map((ql) => renderAssistantInline(ql)).join("<br>")}</blockquote>`);
        continue;
      }

      // Unordered or ordered list
      const listMatch = matchAssistantListLine(line);
      if (listMatch) {
        const parsedList = parseAssistantList(lines, i, listMatch.indent);
        out.push(parsedList.html);
        i = parsedList.nextIdx;
        continue;
      }

      // Standard paragraph (converting single newlines to <br>)
      const pLines = [];
      while (i < n && !isAssistantBlockBoundary(lines, i) && !matchAssistantListLine(lines[i])) {
        pLines.push(renderAssistantInline(lines[i].trim()));
        i++;
      }
      if (!pLines.length) {
        pLines.push(renderAssistantInline(stripped));
        i++;
      }
      out.push(`<p>${pLines.join("<br>")}</p>`);
    }

    return out.join("\n");
  }

  if (typeof window !== "undefined") {
    window.beakerRenderMarkdown = renderAssistantMarkdown;
  }

  const rawAssistantStore = {
    messages: [],
    draft: "",
    attachments: [],
    sending: false,
    clearConfirmOpen: false,
    historyLoaded: false,
    historyLoading: false,
    loadedForUser: null,
    threads: [],
    activeThreadId: null,
    historyDrawerOpen: false,
    webSearchAvailable: false,
    webSearchEnabled: false,
    _webSearchInitialized: false,
    loadingStatusIndex: 0,
  };
  let assistantLoadingTimer = null;

  function startAssistantLoadingStatusCycle() {
    if (assistantLoadingTimer && typeof clearInterval === "function") clearInterval(assistantLoadingTimer);
    sharedAssistantStore.loadingStatusIndex = 0;
    if (typeof setInterval === "function") {
      assistantLoadingTimer = setInterval(() => {
        sharedAssistantStore.loadingStatusIndex = (sharedAssistantStore.loadingStatusIndex + 1) % 3;
      }, 1600);
    }
  }

  function stopAssistantLoadingStatusCycle() {
    if (assistantLoadingTimer && typeof clearInterval === "function") {
      clearInterval(assistantLoadingTimer);
    }
    assistantLoadingTimer = null;
    sharedAssistantStore.loadingStatusIndex = 0;
  }
  const sharedAssistantStore =
    typeof Alpine.reactive === "function"
      ? Alpine.reactive(rawAssistantStore)
      : rawAssistantStore;

  let assistantHistoryPromise = null;
  let activeAssistantAbortController = null;

  function detectCurrentAssistantUserKey() {
    if (
      typeof document !== "undefined" &&
      document.body &&
      typeof document.body.getAttribute === "function"
    ) {
      const bodyUser = document.body.getAttribute("data-current-user");
      if (bodyUser && String(bodyUser).trim()) {
        return String(bodyUser).trim();
      }
    }
    if (typeof window !== "undefined" && window.BEAKER_CURRENT_USER) {
      return String(window.BEAKER_CURRENT_USER).trim();
    }
    return "__default__";
  }

  function normalizeAssistantHistoryMessage(raw) {
    if (!raw || typeof raw !== "object") return null;
    if (raw.role === "tool") return null;
    const role = raw.role === "assistant" ? "assistant" : "user";
    const rawActions = Array.isArray(raw.proposed_actions) ? raw.proposed_actions : [];
    const proposedActions = rawActions.map((a) => ({
      ...a,
      status: a && a.status ? a.status : "pending",
      resultMessage: (a && (a.result_message || a.resultMessage)) || "",
      resultUrl: (a && (a.result_url || a.resultUrl)) || "",
      executedAt: (a && (a.executed_at || a.executedAt)) || null,
      busy: false,
    }));
    return {
      id: raw.id || null,
      thread_id: raw.thread_id || null,
      role,
      content: String(raw.content || ""),
      status: raw.status || "ok",
      debug_info: raw.debug_info || null,
      thinking: raw.thinking || null,
      tool_calls: Array.isArray(raw.tool_calls) ? raw.tool_calls : [],
      citations: Array.isArray(raw.citations) ? raw.citations : [],
      proposed_actions: proposedActions,
      created_at: raw.created_at || null,
    };
  }

  async function refreshAssistantThreads() {
    try {
      const resp = await fetch("/api/assistant/threads", {
        method: "GET",
        headers: { Accept: "application/json" },
      });
      if (!resp || !resp.ok) return sharedAssistantStore.threads;
      const data = await resp.json().catch(() => ({}));
      const list = Array.isArray(data.threads) ? data.threads : [];
      sharedAssistantStore.threads.splice(0, sharedAssistantStore.threads.length, ...list);
      if (list.length > 0) {
        const hasActive = list.some((t) => Number(t.id) === Number(sharedAssistantStore.activeThreadId));
        if (!hasActive) {
          sharedAssistantStore.activeThreadId = list[0].id;
        }
      } else {
        sharedAssistantStore.activeThreadId = null;
      }
    } catch (_err) {
      // Ignore offline errors
    }
    return sharedAssistantStore.threads;
  }

  async function ensureAssistantHistoryLoaded(opts = {}) {
    const force = Boolean(opts && opts.force);
    const explicitThreadId = opts && opts.threadId !== undefined ? opts.threadId : undefined;
    const userKey = detectCurrentAssistantUserKey();
    if (
      sharedAssistantStore.loadedForUser !== null &&
      sharedAssistantStore.loadedForUser !== userKey
    ) {
      sharedAssistantStore.messages.splice(0, sharedAssistantStore.messages.length);
      sharedAssistantStore.threads.splice(0, sharedAssistantStore.threads.length);
      sharedAssistantStore.activeThreadId = null;
      sharedAssistantStore.historyLoaded = false;
      assistantHistoryPromise = null;
    }
    if (
      !force &&
      explicitThreadId === undefined &&
      sharedAssistantStore.historyLoaded &&
      sharedAssistantStore.loadedForUser === userKey
    ) {
      return sharedAssistantStore.messages;
    }
    if (!force && explicitThreadId === undefined && assistantHistoryPromise) {
      return assistantHistoryPromise;
    }
    sharedAssistantStore.historyLoading = true;
    assistantHistoryPromise = (async () => {
      try {
        if (explicitThreadId !== undefined) {
          sharedAssistantStore.activeThreadId = explicitThreadId ? Number(explicitThreadId) : null;
        } else {
          await refreshAssistantThreads();
        }
        const tid = sharedAssistantStore.activeThreadId;
        const url = tid ? `/api/assistant/history?thread_id=${encodeURIComponent(String(tid))}` : "/api/assistant/history";
        const resp = await fetch(url, {
          method: "GET",
          headers: { Accept: "application/json" },
        });
        if (!resp || !resp.ok) {
          return sharedAssistantStore.messages;
        }
        const data = await resp.json().catch(() => ({}));
        const loaded = (Array.isArray(data.messages) ? data.messages : [])
          .map(normalizeAssistantHistoryMessage)
          .filter(Boolean);
        if (sharedAssistantStore.messages.length === 0 || force || explicitThreadId !== undefined) {
          sharedAssistantStore.messages.splice(
            0,
            sharedAssistantStore.messages.length,
            ...loaded
          );
        }
        sharedAssistantStore.loadedForUser = userKey;
        sharedAssistantStore.historyLoaded = true;
      } catch (_err) {
        // Keep current in-memory state if offline or unreachable
      } finally {
        sharedAssistantStore.historyLoading = false;
        assistantHistoryPromise = null;
      }
      return sharedAssistantStore.messages;
    })();
    return assistantHistoryPromise;
  }

  if (typeof window !== "undefined") {
    window.beakerEnsureAssistantHistory = ensureAssistantHistoryLoaded;
  }

  Alpine.data("beakerAssistant", () => ({
    showScrollToBottom: false,
    dragOver: false,
    copiedMsgKey: null,
    _copyTimer: null,

    init() {
      if (this.$el && this.$el.dataset && this.$el.dataset.webAvailable !== undefined) {
        const avail = this.$el.dataset.webAvailable === "true";
        sharedAssistantStore.webSearchAvailable = avail;
        if (!sharedAssistantStore._webSearchInitialized) {
          sharedAssistantStore.webSearchEnabled = avail;
          sharedAssistantStore._webSearchInitialized = true;
        }
      }
      this.loadHistory().then(() => {
        if (sharedAssistantStore.messages.length > 0) {
          this.scrollToBottom();
        }
      });
      if (typeof window !== "undefined") {
        window.addEventListener("beaker-assistant-opened", () => {
          this.scrollToBottom();
        });
      }
    },

    get messages() {
      return sharedAssistantStore.messages;
    },
    get draft() {
      return sharedAssistantStore.draft;
    },
    set draft(val) {
      sharedAssistantStore.draft = val;
    },
    get attachments() {
      return sharedAssistantStore.attachments;
    },
    get sending() {
      return sharedAssistantStore.sending;
    },
    get isLoading() {
      return sharedAssistantStore.sending;
    },
    set sending(val) {
      sharedAssistantStore.sending = val;
    },
    get historyLoading() {
      return sharedAssistantStore.historyLoading;
    },
    get clearConfirmOpen() {
      return sharedAssistantStore.clearConfirmOpen;
    },
    set clearConfirmOpen(val) {
      sharedAssistantStore.clearConfirmOpen = Boolean(val);
    },
    get threads() {
      return sharedAssistantStore.threads;
    },
    get activeThreadId() {
      return sharedAssistantStore.activeThreadId;
    },
    get historyDrawerOpen() {
      return sharedAssistantStore.historyDrawerOpen;
    },
    set historyDrawerOpen(val) {
      sharedAssistantStore.historyDrawerOpen = Boolean(val);
    },
    get webSearchAvailable() {
      return sharedAssistantStore.webSearchAvailable;
    },
    get webSearchEnabled() {
      return sharedAssistantStore.webSearchEnabled;
    },
    toggleWebSearch() {
      if (!sharedAssistantStore.webSearchAvailable || this.sending) return;
      sharedAssistantStore.webSearchEnabled = !sharedAssistantStore.webSearchEnabled;
    },
    get loadingStatusText() {
      const idx = sharedAssistantStore.loadingStatusIndex % 3;
      const keys = [
        ["assistant.status_searching_inventory", "Searching inventory …"],
        ["assistant.status_searching_web", "Searching the web …"],
        ["assistant.status_formulating", "Formulating answer …"],
      ];
      const [key, fallback] = keys[idx];
      if (typeof window.beakerT === "function") {
        const tr = window.beakerT(key);
        if (tr && tr !== key) return tr;
      }
      return fallback;
    },

    formatStepDuration(ms) {
      const num = Number(ms || 0);
      if (!num || num <= 0) return "";
      if (num < 1000) return `${Math.round(num)} ms`;
      return `${(num / 1000).toFixed(1).replace(".", ",")} s`;
    },

    formatProcessSummary(msg) {
      const steps = Array.isArray(msg && msg.tool_calls) ? msg.tool_calls : [];
      const count = steps.length;
      const tr = (k, fb) => {
        if (typeof window.beakerT === "function") {
          const val = window.beakerT(k);
          if (val && val !== k) return val;
        }
        return fb;
      };
      if (count === 0 && msg && msg.thinking) {
        return tr("assistant.thinking_trace_label", "Reasoning");
      }
      const stepLabel = count === 1
        ? tr("assistant.process_steps_one", "step")
        : tr("assistant.process_steps_many", "steps");
      const names = [...new Set(steps.map((s) => s && s.tool).filter(Boolean))].slice(0, 3).join(", ");
      const totalMs = steps.reduce((acc, s) => acc + Number((s && s.duration_ms) || 0), 0);
      const dur = totalMs > 0 ? ` (${this.formatStepDuration(totalMs)})` : "";
      return `${count} ${stepLabel}${names ? ` · ${names}` : ""}${dur}`;
    },

    async switchThread(threadId) {
      if (this.sending) return;
      const tid = Number(threadId);
      if (!tid || tid === Number(sharedAssistantStore.activeThreadId)) return;
      sharedAssistantStore.clearConfirmOpen = false;
      await ensureAssistantHistoryLoaded({ force: true, threadId: tid });
      this.scrollToBottom();
    },

    async createNewThread() {
      if (this.sending) return;
      try {
        const resp = await fetch("/api/assistant/threads", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
        if (!resp || !resp.ok) return;
        const data = await resp.json().catch(() => ({}));
        if (data && data.thread && data.thread.id) {
          await refreshAssistantThreads();
          sharedAssistantStore.activeThreadId = data.thread.id;
          sharedAssistantStore.messages.splice(0, sharedAssistantStore.messages.length);
          sharedAssistantStore.clearConfirmOpen = false;
          this.draft = "";
        }
      } catch (_err) {
        // Ignore
      }
    },

    async deleteThread(threadId) {
      if (this.sending) return;
      const tid = Number(threadId);
      if (!tid) return;
      try {
        const resp = await fetch(`/api/assistant/threads/${encodeURIComponent(String(tid))}`, {
          method: "DELETE",
          headers: { Accept: "application/json" },
        });
        if (!resp || !resp.ok) return;
        const wasActive = Number(sharedAssistantStore.activeThreadId) === tid;
        await refreshAssistantThreads();
        if (wasActive) {
          if (sharedAssistantStore.threads.length > 0 && sharedAssistantStore.activeThreadId) {
            await ensureAssistantHistoryLoaded({ force: true, threadId: sharedAssistantStore.activeThreadId });
          } else {
            sharedAssistantStore.messages.splice(0, sharedAssistantStore.messages.length);
          }
        }
        sharedAssistantStore.clearConfirmOpen = false;
      } catch (_err) {
        // Ignore
      }
    },

    loadHistory(opts = {}) {
      return ensureAssistantHistoryLoaded(opts);
    },

    renderMarkdown(content) {
      return renderAssistantMarkdown(content);
    },

    usePrompt(text) {
      if (this.sending) return;
      const promptText = String(text || "").trim();
      if (!promptText) return;
      this.draft = promptText;
      return this.sendMessage();
    },

    async clearChat(confirmMsg) {
      if (this.sending) return false;
      if (confirmMsg !== false && typeof window !== "undefined") {
        const promptText = String(confirmMsg || "").trim() || "Delete chat history?";
        const confirmLabel =
          typeof window.beakerT === "function" && window.beakerT("assistant.clear_chat") !== "assistant.clear_chat"
            ? window.beakerT("assistant.clear_chat")
            : "Clear chat";
        const confirmed =
          typeof window.beakerConfirm === "function"
            ? await window.beakerConfirm({ message: promptText, confirmText: confirmLabel, tone: "danger" })
            : typeof window.confirm === "function"
              ? window.confirm(promptText)
              : true;
        if (!confirmed) {
          return false;
        }
      }
      try {
        const tid = sharedAssistantStore.activeThreadId;
        const url = tid ? `/api/assistant/history?thread_id=${encodeURIComponent(String(tid))}` : "/api/assistant/history";
        const resp = await fetch(url, {
          method: "DELETE",
          headers: { Accept: "application/json" },
        });
        if (!resp || !resp.ok) {
          return false;
        }
      } catch (_err) {
        return false;
      }
      sharedAssistantStore.messages.splice(0, sharedAssistantStore.messages.length);
      sharedAssistantStore.clearConfirmOpen = false;
      this.draft = "";
      return true;
    },

    detectUiContext() {
      const path = (window.location && window.location.pathname) || "/";
      const ctx = { path };
      const itemMatch = path.match(/^\/items\/(\d+)/);
      if (itemMatch) ctx.item_id = Number(itemMatch[1]);
      const projMatch = path.match(/^\/projects\/(\d+)/);
      if (projMatch) ctx.project_id = Number(projMatch[1]);
      const locMatch = path.match(/^\/locations\/(\d+)/);
      if (locMatch) ctx.location_id = Number(locMatch[1]);
      return ctx;
    },

    onMessagesScroll() {
      const box = this.$refs && this.$refs.scrollBox;
      if (!box) return;
      const distance = box.scrollHeight - box.scrollTop - box.clientHeight;
      this.showScrollToBottom = distance > 120;
    },

    scrollToBottom() {
      this.$nextTick(() => {
        const box = this.$refs && this.$refs.scrollBox;
        if (box) {
          box.scrollTop = box.scrollHeight;
          this.showScrollToBottom = false;
        }
      });
    },

    abortRequest() {
      if (activeAssistantAbortController) {
        activeAssistantAbortController.abort();
        activeAssistantAbortController = null;
      }
      this.sending = false;
    },

    handleFileSelect(evt) {
      const files = evt && evt.target && evt.target.files ? Array.from(evt.target.files) : [];
      if (files.length > 0) {
        this.uploadFiles(files);
      }
      if (evt && evt.target) evt.target.value = "";
    },

    handleDrop(evt) {
      this.dragOver = false;
      const files = evt && evt.dataTransfer && evt.dataTransfer.files ? Array.from(evt.dataTransfer.files) : [];
      if (files.length > 0) {
        this.uploadFiles(files);
      }
    },

    async uploadFiles(files) {
      for (const file of files.slice(0, 5)) {
        if (sharedAssistantStore.attachments.length >= 5) break;
        const placeholder = {
          id: `tmp-${Date.now()}-${Math.random().toString(16).slice(2, 6)}`,
          filename: file.name || "file",
          kind: (file.type || "").startsWith("image/") ? "image" : (file.name || "").toLowerCase().endsWith(".pdf") ? "pdf" : "csv",
          uploading: true,
          error: false,
        };
        sharedAssistantStore.attachments.push(placeholder);
        const idx = sharedAssistantStore.attachments.indexOf(placeholder);
        try {
          const fd = new FormData();
          fd.append("file", file);
          const resp = await fetch("/api/assistant/upload", {
            method: "POST",
            body: fd,
          });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok || !data.attachment) {
            if (idx >= 0) sharedAssistantStore.attachments[idx] = { ...placeholder, uploading: false, error: true };
          } else if (idx >= 0) {
            sharedAssistantStore.attachments[idx] = { ...data.attachment, uploading: false, error: false };
          }
        } catch (_err) {
          if (idx >= 0) sharedAssistantStore.attachments[idx] = { ...placeholder, uploading: false, error: true };
        }
      }
    },

    removeAttachment(idx) {
      if (idx >= 0 && idx < sharedAssistantStore.attachments.length) {
        sharedAssistantStore.attachments.splice(idx, 1);
      }
    },

    async copyMessage(msg, idx) {
      const text = String((msg && msg.content) || "");
      let copied = false;
      if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        try {
          await navigator.clipboard.writeText(text);
          copied = true;
        } catch (_err) {
          copied = false;
        }
      }
      if (!copied && typeof document !== "undefined" && document.body) {
        try {
          const ta = document.createElement("textarea");
          ta.value = text;
          ta.setAttribute("readonly", "");
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          ta.style.pointerEvents = "none";
          document.body.appendChild(ta);
          ta.select();
          copied = document.execCommand("copy");
          document.body.removeChild(ta);
        } catch (_err) {
          copied = false;
        }
      }
      const key = (msg && msg.id) || idx;
      this.copiedMsgKey = key;
      if (this._copyTimer) clearTimeout(this._copyTimer);
      this._copyTimer = setTimeout(() => {
        if (this.copiedMsgKey === key) this.copiedMsgKey = null;
      }, 1500);
    },

    async sendMessage() {
      const text = String(this.draft || "").trim();
      const readyAttachments = sharedAssistantStore.attachments.filter((a) => !a.uploading && !a.error);
      if ((!text && readyAttachments.length === 0) || this.sending) return;

      sharedAssistantStore.loadedForUser = detectCurrentAssistantUserKey();
      sharedAssistantStore.historyLoaded = true;
      const history = sharedAssistantStore.messages
        .filter((m) => m.status !== "aborted" && m.status !== "error")
        .slice(-8)
        .map((m) => ({
          role: m.role,
          content: m.content,
        }));
      const displayMsg = text || readyAttachments.map((a) => `[${a.filename}]`).join(" ");
      const userEntry = {
        role: "user",
        content: displayMsg,
        status: "sending",
        _retryPayload: { text, attachments: readyAttachments },
      };
      sharedAssistantStore.messages.push(userEntry);
      this.draft = "";
      sharedAssistantStore.attachments.splice(0, sharedAssistantStore.attachments.length);

      await this._executeChatRequest(userEntry, text, history, readyAttachments);
    },

    async retryMessage(msgIdx) {
      if (this.sending) return;
      const errMsg = sharedAssistantStore.messages[msgIdx];
      if (!errMsg || (errMsg.status !== "aborted" && errMsg.status !== "error")) return;

      let userIdx = -1;
      for (let i = msgIdx - 1; i >= 0; i--) {
        if (sharedAssistantStore.messages[i] && sharedAssistantStore.messages[i].role === "user") {
          userIdx = i;
          break;
        }
      }
      if (userIdx < 0) return;

      const userEntry = sharedAssistantStore.messages[userIdx];
      const payload = userEntry._retryPayload || {};
      const text = payload.text !== undefined ? payload.text : String(userEntry.content || "");
      const readyAttachments = Array.isArray(payload.attachments) ? payload.attachments : [];
      const history = sharedAssistantStore.messages
        .slice(0, userIdx)
        .filter((m) => m.status !== "aborted" && m.status !== "error")
        .slice(-8)
        .map((m) => ({
          role: m.role,
          content: m.content,
        }));

      // Remove failed/aborted assistant response so retry does not leave stale error bubbles
      sharedAssistantStore.messages.splice(msgIdx, 1);
      userEntry.status = "sending";

      await this._executeChatRequest(userEntry, text, history, readyAttachments);
    },

    async _executeChatRequest(userEntry, text, history, readyAttachments) {
      this.sending = true;
      startAssistantLoadingStatusCycle();
      this.scrollToBottom();

      const controller = typeof AbortController === "function" ? new AbortController() : null;
      activeAssistantAbortController = controller;

      try {
        const fetchOpts = {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message: text,
            history,
            context: this.detectUiContext(),
            attachments: readyAttachments,
            thread_id: sharedAssistantStore.activeThreadId || null,
            web_search: sharedAssistantStore.webSearchAvailable
              ? Boolean(sharedAssistantStore.webSearchEnabled)
              : false,
          }),
        };
        if (controller) {
          fetchOpts.signal = controller.signal;
        }
        const resp = await fetch("/api/assistant/chat", fetchOpts);
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || (data && (data.error || data.error_type === "system_error" || data.status === "error"))) {
          const isToolOutcomeError = Boolean(resp.ok && data && data.status === "error" && data.reply);
          userEntry.status = isToolOutcomeError ? "sent" : "error";
          const actions = Array.isArray(data.proposed_actions)
            ? data.proposed_actions.map((a) => ({
                ...a,
                status: a && a.status ? a.status : "pending",
                resultMessage: (a && (a.result_message || a.resultMessage)) || "",
                resultUrl: (a && (a.result_url || a.resultUrl)) || "",
                executedAt: (a && (a.executed_at || a.executedAt)) || null,
                busy: false,
              }))
            : [];
          sharedAssistantStore.messages.push({
            role: "assistant",
            content: data.reply || data.message || data.detail || `Error (${resp.status})`,
            status: "error",
            errorType: data.error_type || (resp.status >= 500 ? "system_error" : "client_error"),
            errorCode: data.code || "",
            debug_info: data.debug_info || null,
            tool_calls: Array.isArray(data.tool_calls) ? data.tool_calls : [],
            citations: Array.isArray(data.citations) ? data.citations : [],
            proposed_actions: actions,
          });
        } else {
          userEntry.status = "sent";
          const actions = Array.isArray(data.proposed_actions)
            ? data.proposed_actions.map((a) => ({
                ...a,
                status: a && a.status ? a.status : "pending",
                resultMessage: (a && (a.result_message || a.resultMessage)) || "",
                resultUrl: (a && (a.result_url || a.resultUrl)) || "",
                executedAt: (a && (a.executed_at || a.executedAt)) || null,
                busy: false,
              }))
            : [];
          sharedAssistantStore.messages.push({
            role: "assistant",
            content: data.reply || "",
            status: data.status || "ok",
            debug_info: data.debug_info || null,
            thinking: data.thinking || null,
            tool_calls: data.tool_calls || [],
            citations: data.citations || [],
            proposed_actions: actions,
          });
          if (data.thread_id) {
            const tid = Number(data.thread_id);
            const activeThread = sharedAssistantStore.threads.find((t) => Number(t.id) === tid);
            const wasNewThread = !activeThread || activeThread.title === "New Chat" || activeThread.title === "Neuer Chat";
            sharedAssistantStore.activeThreadId = tid;
            refreshAssistantThreads();
            if (wasNewThread && typeof setTimeout === "function") {
              setTimeout(() => {
                refreshAssistantThreads();
              }, 2500);
            }
          }
        }
      } catch (err) {
        if (err && err.name === "AbortError") {
          userEntry.status = "aborted";
          const abortedLabel =
            typeof window.beakerT === "function" && window.beakerT("assistant.aborted_msg") !== "assistant.aborted_msg"
              ? window.beakerT("assistant.aborted_msg")
              : "Request aborted.";
          sharedAssistantStore.messages.push({
            role: "assistant",
            content: abortedLabel,
            status: "aborted",
          });
          return;
        }
        userEntry.status = "error";
        sharedAssistantStore.messages.push({
          role: "assistant",
          content: String(err || "Network error"),
          status: "error",
        });
      } finally {
        if (activeAssistantAbortController === controller) {
          activeAssistantAbortController = null;
        }
        stopAssistantLoadingStatusCycle();
        this.sending = false;
        this.scrollToBottom();
      }
    },

    async confirmAction(act) {
      if (!act || !act.confirm_token || act.busy || act.status === "executed" || act.status === "confirmed") return;
      act.busy = true;
      const isMcpTool = act.action_type === "mcp_call_tool";
      if (isMcpTool) {
        this.sending = true;
        this.scrollToBottom();
      }
      try {
        const resp = await fetch("/api/assistant/confirm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirm_token: act.confirm_token }),
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.status === 409) {
          act.status = "executed";
          act.resultMessage = data.detail || "Action has already been executed.";
        } else if (!resp.ok) {
          act.status = "failed";
          act.resultMessage = data.detail || `Action failed (${resp.status})`;
        } else {
          act.status = data.status || "executed";
          act.resultMessage = data.message || "Confirmed.";
          act.resultUrl = data.url || "";
          act.executedAt = data.executed_at || null;
          if (data.followup_message) {
            const followup = normalizeAssistantHistoryMessage(data.followup_message);
            if (followup) {
              sharedAssistantStore.messages.push(followup);
              this.scrollToBottom();
            }
          }
        }
      } catch (err) {
        act.status = "failed";
        act.resultMessage = String(err || "Confirmation failed");
      } finally {
        act.busy = false;
        if (isMcpTool) {
          this.sending = false;
          this.scrollToBottom();
        }
      }
    },

    async cancelAction(act) {
      if (!act || act.busy || act.status === "executed" || act.status === "confirmed") return;
      act.busy = true;
      try {
        if (act.confirm_token) {
          const resp = await fetch("/api/assistant/cancel", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ confirm_token: act.confirm_token }),
          });
          if (resp.status === 409) {
            act.status = "executed";
            return;
          }
        }
        act.status = "cancelled";
      } catch (_err) {
        act.status = "cancelled";
      } finally {
        act.busy = false;
      }
    },
  }));

  const BEAKER_RECENT_LOCS_KEY = "beaker_recent_locations_v1";

  function readRecentLocationIds() {
    try {
      const raw = localStorage.getItem(BEAKER_RECENT_LOCS_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.map(String).slice(0, 6) : [];
    } catch (_e) {
      return [];
    }
  }

  function writeRecentLocationId(locId) {
    const idStr = String(locId || "").trim();
    if (!idStr) return;
    try {
      const prev = readRecentLocationIds().filter((x) => x !== idStr);
      const next = [idStr, ...prev].slice(0, 3);
      localStorage.setItem(BEAKER_RECENT_LOCS_KEY, JSON.stringify(next));
      window.dispatchEvent(new CustomEvent("beaker:recent-locations-updated"));
    } catch (_e) {
      // ignore storage errors
    }
  }

  Alpine.data("beakerLocationPicker", (config = {}) => ({
    mode: "cascade",
    selectedLocationId: config.initialId ? String(config.initialId) : "",
    allowEmpty: config.allowEmpty !== false,
    required: Boolean(config.required),
    i18n: config.i18n || {},

    selectedRoomId: "",
    selectedCabinetId: "",
    selectedBinId: "",

    roomSearch: "",
    cabinetSearch: "",
    roomDropdownOpen: false,
    cabinetDropdownOpen: false,

    visualRoomId: "",
    visualCabinetId: "",
    visualRoomSearch: "",
    visualCabinetSearch: "",
    visualRoomDropdownOpen: false,
    visualCabinetDropdownOpen: false,
    hoveredBoxId: null,

    recentIds: readRecentLocationIds(),
    _catalog: [],
    _byId: {},
    _childrenMap: {},
    _allowedSet: null,
    _syncing: false,

    init() {
      const rawCatalog = Array.isArray(config.locations) && config.locations.length
        ? config.locations
        : (Array.isArray(window.__beakerLocCatalog) ? window.__beakerLocCatalog : []);
      this._catalog = rawCatalog;
      this._byId = {};
      this._childrenMap = {};
      for (const loc of rawCatalog) {
        const idStr = String(loc.id);
        this._byId[idStr] = loc;
        const pKey = loc.parent_id != null ? String(loc.parent_id) : "__root__";
        if (!this._childrenMap[pKey]) this._childrenMap[pKey] = [];
        this._childrenMap[pKey].push(loc);
      }
      if (Array.isArray(config.allowedIds)) {
        this._allowedSet = new Set(config.allowedIds.map(String));
      } else {
        this._allowedSet = null;
      }

      this.$watch("selectedLocationId", (val) => {
        const norm = val == null ? "" : String(val);
        if (this.$refs.hiddenSelect && this.$refs.hiddenSelect.value !== norm) {
          this.$refs.hiddenSelect.value = norm;
          this.$refs.hiddenSelect.dispatchEvent(new Event("change", { bubbles: true }));
        }
        if (!this._syncing) {
          this.syncFromLocationId(norm);
        }
      });

      if (this.selectedLocationId) {
        this.syncFromLocationId(this.selectedLocationId);
      } else if (this.rooms.length === 1 && this.rooms[0].id === "__root__") {
        this.selectedRoomId = "__root__";
      }

      this.initVisualDefaults();

      window.addEventListener("beaker:recent-locations-updated", () => {
        this.recentIds = readRecentLocationIds();
      });

      const form = this.$el.closest("form");
      if (form) {
        form.addEventListener("submit", () => {
          if (this.selectedLocationId) {
            writeRecentLocationId(this.selectedLocationId);
          }
        });
      }
    },

    isAllowed(id) {
      if (id == null || id === "" || String(id).startsWith("__")) return false;
      const idStr = String(id);
      if (!this._byId[idStr]) return false;
      return this._allowedSet ? this._allowedSet.has(idStr) : true;
    },

    isContainerType(loc) {
      if (!loc) return false;
      const ht = (loc.hierarchy_type || "").toLowerCase();
      if (ht === "cabinet" || ht === "shelf" || ht === "collection") return true;
      const kids = this._childrenMap[String(loc.id)] || [];
      return kids.length > 0 && ht !== "drawer" && ht !== "bin" && ht !== "compartment";
    },

    get rooms() {
      const realRooms = this._catalog
        .filter((l) => l.hierarchy_type === "room")
        .sort((a, b) => a.name.localeCompare(b.name));
      const rootNonRooms = (this._childrenMap["__root__"] || []).filter(
        (l) => l.hierarchy_type !== "room"
      );
      const list = realRooms.map((r) => ({
        id: String(r.id),
        name: r.name,
        code: r.code,
        isVirtual: false,
      }));
      if (rootNonRooms.length > 0 || list.length === 0) {
        list.push({
          id: "__root__",
          name: this.i18n.roomNoneOpt || "— All / No room —",
          code: "",
          isVirtual: true,
        });
      }
      return list;
    },

    get filteredRooms() {
      const q = this.roomSearch.trim().toLowerCase();
      if (!q) return this.rooms;
      return this.rooms.filter(
        (r) => r.name.toLowerCase().includes(q) || (r.code && r.code.toLowerCase().includes(q))
      );
    },

    get selectedRoomLabel() {
      const found = this.rooms.find((r) => r.id === this.selectedRoomId);
      return found ? found.name : (this.i18n.roomNoneOpt || "—");
    },

    _collectCabinetsUnder(parentKey) {
      const direct = this._childrenMap[parentKey] || [];
      const out = [];
      for (const child of direct) {
        if (child.hierarchy_type === "room") continue;
        if (this.isContainerType(child)) {
          out.push(child);
        }
      }
      return out.sort((a, b) => a.name.localeCompare(b.name));
    },

    get cabinets() {
      if (!this.selectedRoomId) return [];
      const out = [];
      if (this.selectedRoomId === "__root__") {
        const rootNonRooms = (this._childrenMap["__root__"] || []).filter(
          (l) => l.hierarchy_type !== "room"
        );
        const containers = rootNonRooms
          .filter((l) => this.isContainerType(l))
          .sort((a, b) => a.name.localeCompare(b.name));
        const directLeaves = rootNonRooms.filter(
          (l) => !this.isContainerType(l) && this.isAllowed(l.id)
        );
        if (directLeaves.length > 0) {
          out.push({
            id: "__direct_root__",
            name: this.i18n.cabinetNoneOpt || "— Directly in room —",
            code: "",
            isVirtual: true,
          });
        }
        for (const c of containers) {
          out.push({ id: String(c.id), name: c.name, code: c.code, isVirtual: false });
        }
        return out;
      }

      const directKids = this._childrenMap[this.selectedRoomId] || [];
      const containers = directKids
        .filter((l) => this.isContainerType(l))
        .sort((a, b) => a.name.localeCompare(b.name));
      const directLeaves = directKids.filter(
        (l) => !this.isContainerType(l) && this.isAllowed(l.id)
      );
      if (directLeaves.length > 0 || this.isAllowed(this.selectedRoomId)) {
        out.push({
          id: "__direct_room__",
          name: this.i18n.cabinetNoneOpt || "— Directly in room —",
          code: "",
          isVirtual: true,
        });
      }
      for (const c of containers) {
        out.push({ id: String(c.id), name: c.name, code: c.code, isVirtual: false });
      }
      return out;
    },

    get filteredCabinets() {
      const q = this.cabinetSearch.trim().toLowerCase();
      if (!q) return this.cabinets;
      return this.cabinets.filter(
        (c) => c.name.toLowerCase().includes(q) || (c.code && c.code.toLowerCase().includes(q))
      );
    },

    get selectedCabinetLabel() {
      const found = this.cabinets.find((c) => c.id === this.selectedCabinetId);
      return found ? found.name : (this.i18n.cabinetNoneOpt || "—");
    },

    get bins() {
      if (!this.selectedCabinetId) return [];
      const out = [];
      if (this.selectedCabinetId === "__direct_root__") {
        const rootLeaves = (this._childrenMap["__root__"] || []).filter(
          (l) => l.hierarchy_type !== "room" && !this.isContainerType(l) && this.isAllowed(l.id)
        );
        return rootLeaves
          .sort((a, b) => a.name.localeCompare(b.name))
          .map((l) => ({ id: String(l.id), label: l.code ? `${l.name} (${l.code})` : l.name }));
      }
      if (this.selectedCabinetId === "__direct_room__") {
        const roomLeaves = (this._childrenMap[this.selectedRoomId] || []).filter(
          (l) => !this.isContainerType(l) && this.isAllowed(l.id)
        );
        return roomLeaves
          .sort((a, b) => a.name.localeCompare(b.name))
          .map((l) => ({ id: String(l.id), label: l.code ? `${l.name} (${l.code})` : l.name }));
      }

      const walk = (parentId, prefix) => {
        const kids = (this._childrenMap[String(parentId)] || []).slice().sort((a, b) =>
          a.name.localeCompare(b.name)
        );
        for (const k of kids) {
          const baseName = prefix ? `${prefix} › ${k.name}` : k.name;
          if (this.isAllowed(k.id)) {
            out.push({
              id: String(k.id),
              label: k.code ? `${baseName} (${k.code})` : baseName,
            });
          }
          walk(k.id, baseName);
        }
      };
      walk(this.selectedCabinetId, "");
      return out;
    },

    onRoomChange(roomId) {
      this.selectedRoomId = roomId || "";
      this.selectedCabinetId = "";
      this.selectedBinId = "";
      this.cabinetSearch = "";
      this.roomDropdownOpen = false;

      this._syncing = true;
      if (this.selectedRoomId && !this.selectedRoomId.startsWith("__") && this.isAllowed(this.selectedRoomId)) {
        this.selectedLocationId = this.selectedRoomId;
      } else if (this.allowEmpty) {
        this.selectedLocationId = "";
      }
      this._syncing = false;
    },

    onCabinetChange(cabId) {
      this.selectedCabinetId = cabId || "";
      this.selectedBinId = "";
      this.cabinetDropdownOpen = false;

      this._syncing = true;
      if (this.selectedCabinetId && !this.selectedCabinetId.startsWith("__")) {
        if (this.isAllowed(this.selectedCabinetId)) {
          this.selectedLocationId = this.selectedCabinetId;
          writeRecentLocationId(this.selectedCabinetId);
        } else if (this.allowEmpty) {
          this.selectedLocationId = "";
        }
        const cabObj = this._byId[this.selectedCabinetId];
        if (cabObj && cabObj.image_path) {
          this.syncVisualToCabinet(this.selectedCabinetId);
        }
      } else if (this.selectedCabinetId === "__direct_room__" && this.isAllowed(this.selectedRoomId)) {
        this.selectedLocationId = this.selectedRoomId;
      } else if (this.selectedRoomId && !this.selectedRoomId.startsWith("__") && this.isAllowed(this.selectedRoomId)) {
        this.selectedLocationId = this.selectedRoomId;
      } else if (this.allowEmpty) {
        this.selectedLocationId = "";
      }
      this._syncing = false;
    },

    onBinChange(binId) {
      this.selectedBinId = binId || "";
      this._syncing = true;
      if (this.selectedBinId && this.isAllowed(this.selectedBinId)) {
        this.selectedLocationId = this.selectedBinId;
        writeRecentLocationId(this.selectedBinId);
      } else if (this.selectedCabinetId && !this.selectedCabinetId.startsWith("__") && this.isAllowed(this.selectedCabinetId)) {
        this.selectedLocationId = this.selectedCabinetId;
      } else if (this.selectedRoomId && !this.selectedRoomId.startsWith("__") && this.isAllowed(this.selectedRoomId)) {
        this.selectedLocationId = this.selectedRoomId;
      } else if (this.allowEmpty) {
        this.selectedLocationId = "";
      }
      this._syncing = false;
    },

    syncFromLocationId(locId) {
      const idStr = String(locId || "").trim();
      if (!idStr || !this._byId[idStr]) {
        if (!idStr && this.allowEmpty) {
          this.selectedBinId = "";
        }
        return;
      }
      const chain = [];
      let curr = this._byId[idStr];
      const seen = new Set();
      while (curr && !seen.has(curr.id)) {
        seen.add(curr.id);
        chain.unshift(curr);
        curr = curr.parent_id != null ? this._byId[String(curr.parent_id)] : null;
      }

      const roomNode = chain.find((n) => n.hierarchy_type === "room");
      const cabNode = chain.find((n) => n !== roomNode && this.isContainerType(n));

      if (roomNode) {
        this.selectedRoomId = String(roomNode.id);
      } else {
        this.selectedRoomId = "__root__";
      }

      if (cabNode) {
        this.selectedCabinetId = String(cabNode.id);
        this.selectedBinId = String(cabNode.id) === idStr ? "" : idStr;
        if (cabNode.image_path) {
          this.syncVisualToCabinet(String(cabNode.id));
        }
      } else if (roomNode && String(roomNode.id) === idStr) {
        this.selectedCabinetId = "";
        this.selectedBinId = "";
      } else {
        this.selectedCabinetId = roomNode ? "__direct_room__" : "__direct_root__";
        this.selectedBinId = idStr;
      }
    },

    selectLocation(locId) {
      const idStr = String(locId || "").trim();
      if (!this.isAllowed(idStr)) return;
      this.selectedLocationId = idStr;
      this.syncFromLocationId(idStr);
      writeRecentLocationId(idStr);
    },

    get recentLocations() {
      const out = [];
      for (const idStr of this.recentIds) {
        if (this.isAllowed(idStr) && this._byId[idStr]) {
          out.push(this._byId[idStr]);
          if (out.length >= 3) break;
        }
      }
      return out;
    },

    // --- Mode 2: Visual Cabinet Picker ---
    _hasBboxChildren(cabId) {
      const kids = this._childrenMap[String(cabId)] || [];
      return kids.some((k) => k.visual_bbox && typeof k.visual_bbox === "object");
    },

    _findAncestorRoomId(loc) {
      let curr = loc;
      const seen = new Set();
      while (curr && !seen.has(curr.id)) {
        seen.add(curr.id);
        if (curr.hierarchy_type === "room") return String(curr.id);
        curr = curr.parent_id != null ? this._byId[String(curr.parent_id)] : null;
      }
      return "__root__";
    },

    get visualCabinetsAll() {
      return this._catalog
        .filter((l) => Boolean(l.image_path) && this._hasBboxChildren(l.id))
        .sort((a, b) => a.name.localeCompare(b.name));
    },

    get hasVisualMode() {
      return this.visualCabinetsAll.length > 0;
    },

    get visualRooms() {
      const roomIds = new Set();
      for (const cab of this.visualCabinetsAll) {
        roomIds.add(this._findAncestorRoomId(cab));
      }
      const list = [];
      for (const rid of roomIds) {
        if (rid === "__root__") continue;
        const r = this._byId[rid];
        if (r) list.push({ id: String(r.id), name: r.name, code: r.code });
      }
      list.sort((a, b) => a.name.localeCompare(b.name));
      if (roomIds.has("__root__")) {
        list.push({
          id: "__root__",
          name: this.i18n.roomNoneOpt || "— All / No room —",
          code: "",
        });
      }
      return list;
    },

    get filteredVisualRooms() {
      const q = this.visualRoomSearch.trim().toLowerCase();
      if (!q) return this.visualRooms;
      return this.visualRooms.filter(
        (r) => r.name.toLowerCase().includes(q) || (r.code && r.code.toLowerCase().includes(q))
      );
    },

    get selectedVisualRoomLabel() {
      const found = this.visualRooms.find((r) => r.id === this.visualRoomId);
      return found ? found.name : (this.i18n.roomNoneOpt || "—");
    },

    get visualCabinetsForRoom() {
      if (!this.visualRoomId) return [];
      return this.visualCabinetsAll.filter(
        (cab) => this._findAncestorRoomId(cab) === this.visualRoomId
      );
    },

    get filteredVisualCabinets() {
      const q = this.visualCabinetSearch.trim().toLowerCase();
      if (!q) return this.visualCabinetsForRoom;
      return this.visualCabinetsForRoom.filter(
        (c) => c.name.toLowerCase().includes(q) || (c.code && c.code.toLowerCase().includes(q))
      );
    },

    get selectedVisualCabinetLabel() {
      const found = this.visualCabinetsForRoom.find((c) => String(c.id) === this.visualCabinetId);
      return found ? found.name : "—";
    },

    get activeVisualCabinet() {
      return this.visualCabinetId ? (this._byId[this.visualCabinetId] || null) : null;
    },

    get activeVisualBoxes() {
      if (!this.visualCabinetId) return [];
      const kids = this._childrenMap[this.visualCabinetId] || [];
      return kids.filter((k) => k.visual_bbox && typeof k.visual_bbox === "object");
    },

    initVisualDefaults() {
      const vRooms = this.visualRooms;
      if (!vRooms.length) return;
      if (!this.visualRoomId || !vRooms.some((r) => r.id === this.visualRoomId)) {
        this.visualRoomId = vRooms[0].id;
      }
      const vCabs = this.visualCabinetsForRoom;
      if (vCabs.length && (!this.visualCabinetId || !vCabs.some((c) => String(c.id) === this.visualCabinetId))) {
        this.visualCabinetId = String(vCabs[0].id);
      }
    },

    onVisualRoomChange(roomId) {
      this.visualRoomId = roomId || "";
      this.visualRoomDropdownOpen = false;
      this.visualCabinetSearch = "";
      const vCabs = this.visualCabinetsForRoom;
      this.visualCabinetId = vCabs.length ? String(vCabs[0].id) : "";
    },

    onVisualCabinetChange(cabId) {
      this.visualCabinetId = cabId ? String(cabId) : "";
      this.visualCabinetDropdownOpen = false;
    },

    syncVisualToCabinet(cabId) {
      const cab = this._byId[String(cabId)];
      if (!cab || !cab.image_path || !this._hasBboxChildren(cab.id)) return;
      this.visualRoomId = this._findAncestorRoomId(cab);
      this.visualCabinetId = String(cab.id);
    },

    pickVisualBox(box) {
      if (!box || !this.isAllowed(box.id)) return;
      this.selectLocation(box.id);
    },
  }));

  Alpine.data("filamentColorPicker", () => ({
    isOpen: false,
    isMatchMode: false,
    cameraPreviewActive: false,
    crosshairX: 50,
    crosshairY: 50,
    tab: "grid",
    hex: "",
    hexInput: "",
    r: 136,
    g: 136,
    b: 136,
    h: 0,
    s: 0,
    v: 53,
    eyeDropperSupported: typeof window !== "undefined" && "EyeDropper" in window,
    savedColors: [],
    gridRows: [],
    _internalUpdate: false,
    _draggingSpectrum: false,
    _storageKey: "beaker.filament.saved_colors",

    init() {
      this.isMatchMode = !!(this.$el && this.$el.dataset && this.$el.dataset.mode === "match");
      this.gridRows = this.buildGrid();
      this.loadSavedColors();
      const initialHex = (this.$el && this.$el.dataset ? this.$el.dataset.initialHex : "") || "";
      const norm = this.normalizeHex(initialHex);
      if (norm) {
        this.setFromHex(norm, false);
      } else {
        this.hex = "";
        this.hexInput = "";
      }
      this.$watch("hex", (val) => {
        if (this._internalUpdate) return;
        const n = this.normalizeHex(val);
        if (n) {
          this.setFromHex(n, false);
        } else if (!val || String(val).trim() === "") {
          this.hexInput = "";
        }
      });
    },

    buildGrid() {
      const grayRow = [
        "#FFFFFF", "#EBEBEB", "#D6D6D6", "#C2C2C2", "#ADADAD", "#999999",
        "#858585", "#707070", "#5C5C5C", "#474747", "#292929", "#000000",
      ];
      const hues = [0, 18, 34, 46, 56, 82, 130, 168, 195, 220, 265, 315];
      const levels = [
        [85, 18], [88, 26], [90, 34], [92, 42], [95, 50],
        [92, 60], [88, 70], [85, 80], [80, 90],
      ];
      const rows = [grayRow];
      for (const [sat, lig] of levels) {
        rows.push(hues.map((hue) => this.hslToHex(hue, sat, lig)));
      }
      return rows;
    },

    hslToHex(h, s, l) {
      const sn = s / 100;
      const ln = l / 100;
      const c = (1 - Math.abs(2 * ln - 1)) * sn;
      const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
      const m = ln - c / 2;
      let r1 = 0, g1 = 0, b1 = 0;
      if (h < 60) { r1 = c; g1 = x; }
      else if (h < 120) { r1 = x; g1 = c; }
      else if (h < 180) { g1 = c; b1 = x; }
      else if (h < 240) { g1 = x; b1 = c; }
      else if (h < 300) { r1 = x; b1 = c; }
      else { r1 = c; b1 = x; }
      return this.rgbToHex(
        Math.round((r1 + m) * 255),
        Math.round((g1 + m) * 255),
        Math.round((b1 + m) * 255),
      );
    },

    normalizeHex(val) {
      if (val === null || val === undefined) return "";
      let s = String(val).trim();
      if (!s) return "";
      if (!s.startsWith("#")) s = "#" + s;
      if (/^#[0-9a-fA-F]{3}$/.test(s)) {
        s = "#" + s[1] + s[1] + s[2] + s[2] + s[3] + s[3];
      }
      if (!/^#[0-9a-fA-F]{6}$/.test(s)) return "";
      return s.toUpperCase();
    },

    hexToRgb(hex) {
      const n = this.normalizeHex(hex);
      if (!n) return { r: 136, g: 136, b: 136 };
      return {
        r: parseInt(n.slice(1, 3), 16),
        g: parseInt(n.slice(3, 5), 16),
        b: parseInt(n.slice(5, 7), 16),
      };
    },

    rgbToHex(r, g, b) {
      const toH = (n) => Math.max(0, Math.min(255, Math.round(Number(n) || 0)))
        .toString(16).padStart(2, "0").toUpperCase();
      return "#" + toH(r) + toH(g) + toH(b);
    },

    rgbToHsv(r, g, b) {
      const rn = r / 255, gn = g / 255, bn = b / 255;
      const max = Math.max(rn, gn, bn), min = Math.min(rn, gn, bn);
      const d = max - min;
      let h = 0;
      if (d !== 0) {
        if (max === rn) h = ((gn - bn) / d) % 6;
        else if (max === gn) h = (bn - rn) / d + 2;
        else h = (rn - gn) / d + 4;
        h = Math.round(h * 60);
        if (h < 0) h += 360;
      }
      const s = max === 0 ? 0 : Math.round((d / max) * 100);
      const v = Math.round(max * 100);
      return { h, s, v };
    },

    hsvToRgb(h, s, v) {
      const hn = ((h % 360) + 360) % 360;
      const sn = Math.max(0, Math.min(100, s)) / 100;
      const vn = Math.max(0, Math.min(100, v)) / 100;
      const c = vn * sn;
      const x = c * (1 - Math.abs(((hn / 60) % 2) - 1));
      const m = vn - c;
      let r1 = 0, g1 = 0, b1 = 0;
      if (hn < 60) { r1 = c; g1 = x; }
      else if (hn < 120) { r1 = x; g1 = c; }
      else if (hn < 180) { g1 = c; b1 = x; }
      else if (hn < 240) { g1 = x; b1 = c; }
      else if (hn < 300) { r1 = x; b1 = c; }
      else { r1 = c; b1 = x; }
      return {
        r: Math.round((r1 + m) * 255),
        g: Math.round((g1 + m) * 255),
        b: Math.round((b1 + m) * 255),
      };
    },

    setFromHex(val, updateModel = true) {
      const norm = this.normalizeHex(val);
      if (!norm) return;
      const rgb = this.hexToRgb(norm);
      const hsv = this.rgbToHsv(rgb.r, rgb.g, rgb.b);
      this.r = rgb.r;
      this.g = rgb.g;
      this.b = rgb.b;
      this.h = hsv.h;
      this.s = hsv.s;
      this.v = hsv.v;
      this.hexInput = norm;
      if (updateModel) {
        this._internalUpdate = true;
        this.hex = norm;
        this.$nextTick(() => { this._internalUpdate = false; });
      } else {
        this.hex = norm;
      }
    },

    setFromRgb() {
      this.r = Math.max(0, Math.min(255, Math.round(Number(this.r) || 0)));
      this.g = Math.max(0, Math.min(255, Math.round(Number(this.g) || 0)));
      this.b = Math.max(0, Math.min(255, Math.round(Number(this.b) || 0)));
      const norm = this.rgbToHex(this.r, this.g, this.b);
      const hsv = this.rgbToHsv(this.r, this.g, this.b);
      this.h = hsv.h;
      this.s = hsv.s;
      this.v = hsv.v;
      this.hexInput = norm;
      this._internalUpdate = true;
      this.hex = norm;
      this.$nextTick(() => { this._internalUpdate = false; });
    },

    setFromHsv() {
      const rgb = this.hsvToRgb(this.h, this.s, this.v);
      this.r = rgb.r;
      this.g = rgb.g;
      this.b = rgb.b;
      const norm = this.rgbToHex(this.r, this.g, this.b);
      this.hexInput = norm;
      this._internalUpdate = true;
      this.hex = norm;
      this.$nextTick(() => { this._internalUpdate = false; });
    },

    onHexInput(val) {
      this.hexInput = val;
      const trimmed = String(val || "").trim();
      if (trimmed === "") {
        this._internalUpdate = true;
        this.hex = "";
        this.$nextTick(() => { this._internalUpdate = false; });
        return;
      }
      const norm = this.normalizeHex(trimmed);
      if (norm) {
        const rgb = this.hexToRgb(norm);
        const hsv = this.rgbToHsv(rgb.r, rgb.g, rgb.b);
        this.r = rgb.r;
        this.g = rgb.g;
        this.b = rgb.b;
        this.h = hsv.h;
        this.s = hsv.s;
        this.v = hsv.v;
        this._internalUpdate = true;
        this.hex = norm;
        this.$nextTick(() => { this._internalUpdate = false; });
      }
    },

    onHexBlur() {
      const norm = this.normalizeHex(this.hexInput);
      if (norm) {
        this.hexInput = norm;
      } else if (String(this.hexInput || "").trim() === "") {
        this.hex = "";
        this.hexInput = "";
      } else {
        this.hexInput = this.hex || "";
      }
    },

    previewHex() {
      return this.normalizeHex(this.hex) || "#888888";
    },

    swatchStyle(val) {
      const norm = this.normalizeHex(val);
      if (!norm) return "background-color: transparent;";
      return `background-color: ${norm};`;
    },

    isSelected(cellHex) {
      return this.normalizeHex(this.hex) === this.normalizeHex(cellHex);
    },

    toggle() {
      this.isOpen = !this.isOpen;
    },

    close() {
      this.isOpen = false;
    },

    startSpectrumDrag(event) {
      this._draggingSpectrum = true;
      this.updateSpectrumFromEvent(event);
      const onMove = (e) => {
        if (this._draggingSpectrum) this.updateSpectrumFromEvent(e);
      };
      const onUp = () => {
        this._draggingSpectrum = false;
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    },

    updateSpectrumFromEvent(event) {
      const box = this.$refs.spectrumBox;
      if (!box) return;
      const rect = box.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const x = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
      const y = Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height));
      this.h = Math.round(x * 360);
      this.s = Math.round((1 - y) * 100);
      if (this.v < 5) this.v = 100;
      this.setFromHsv();
    },

    async pickEyeDropper() {
      if (!this.eyeDropperSupported) return;
      try {
        const dropper = new window.EyeDropper();
        const result = await dropper.open();
        if (result && result.sRGBHex) {
          this.setFromHex(result.sRGBHex);
          if (this.isMatchMode) {
            this.applyMatchColor();
          }
        }
      } catch (_err) {
        // User cancelled EyeDropper
      }
    },

    loadSavedColors() {
      try {
        const raw = localStorage.getItem(this._storageKey);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          this.savedColors = parsed
            .map((c) => this.normalizeHex(c))
            .filter(Boolean)
            .slice(0, 12);
        }
      } catch (_err) {
        this.savedColors = [];
      }
    },

    saveCurrentColor() {
      const norm = this.normalizeHex(this.hex) || this.previewHex();
      const next = [norm, ...this.savedColors.filter((c) => c !== norm)].slice(0, 12);
      this.savedColors = next;
      try {
        localStorage.setItem(this._storageKey, JSON.stringify(next));
      } catch (_err) {
        // Ignore storage quota errors
      }
    },

    onCameraFileSelected(event) {
      const input = event && event.target;
      const file = input && input.files && input.files[0];
      if (!file) return;
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        try {
          const canvas = this.$refs.cameraCanvas;
          if (!canvas) return;
          const maxDim = 480;
          const scale = Math.min(1, maxDim / Math.max(img.naturalWidth || 1, img.naturalHeight || 1));
          const w = Math.max(1, Math.round((img.naturalWidth || 1) * scale));
          const h = Math.max(1, Math.round((img.naturalHeight || 1) * scale));
          canvas.width = w;
          canvas.height = h;
          const ctx = canvas.getContext("2d", { willReadFrequently: true });
          if (!ctx) return;
          ctx.drawImage(img, 0, 0, w, h);
          this.cameraPreviewActive = true;
          this.sampleCanvasArea(Math.floor(w / 2), Math.floor(h / 2));
        } finally {
          URL.revokeObjectURL(url);
          if (input) input.value = "";
        }
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        if (input) input.value = "";
      };
      img.src = url;
    },

    pickCanvasColor(event) {
      const canvas = this.$refs.cameraCanvas;
      if (!canvas || !canvas.width || !canvas.height) return;
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const cx = Math.max(0, Math.min(canvas.width - 1, Math.round(((event.clientX - rect.left) / rect.width) * canvas.width)));
      const cy = Math.max(0, Math.min(canvas.height - 1, Math.round(((event.clientY - rect.top) / rect.height) * canvas.height)));
      this.sampleCanvasArea(cx, cy);
    },

    sampleCanvasArea(cx, cy) {
      const canvas = this.$refs.cameraCanvas;
      if (!canvas || !canvas.width || !canvas.height) return;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) return;
      const x0 = Math.max(0, cx - 4);
      const y0 = Math.max(0, cy - 4);
      const x1 = Math.min(canvas.width - 1, cx + 4);
      const y1 = Math.min(canvas.height - 1, cy + 4);
      const w = x1 - x0 + 1;
      const h = y1 - y0 + 1;
      const data = ctx.getImageData(x0, y0, w, h).data;
      let sumR = 0, sumG = 0, sumB = 0;
      const count = w * h;
      for (let i = 0; i < data.length; i += 4) {
        sumR += data[i];
        sumG += data[i + 1];
        sumB += data[i + 2];
      }
      this.crosshairX = Math.round((cx / canvas.width) * 1000) / 10;
      this.crosshairY = Math.round((cy / canvas.height) * 1000) / 10;
      this.setFromHex(
        this.rgbToHex(Math.round(sumR / count), Math.round(sumG / count), Math.round(sumB / count)),
      );
    },

    clearCameraPreview() {
      this.cameraPreviewActive = false;
    },

    applyMatchColor() {
      const targetHex = this.normalizeHex(this.hex) || this.previewHex();
      if (!targetHex) return;
      this.close();
      const input = document.getElementById("inv-filter-match-hex");
      if (input) {
        input.value = targetHex;
        const form = input.closest("form");
        if (form) {
          if (window.htmx) {
            window.htmx.trigger(form, "submit");
          } else {
            form.submit();
          }
          return;
        }
      }
      const url = new URL(window.location.href);
      url.searchParams.set("domain", "filament");
      url.searchParams.set("match_hex", targetHex);
      window.location.href = url.toString();
    },
  }));
});
