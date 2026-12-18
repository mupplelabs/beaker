/**
 * BEAKER Global Confirmation Dialog Helper
 *
 * - On true mobile/tablet devices (`isMobileNativeConfirm()`):
 *   - 2-button confirmations delegate to native `window.confirm(message)`.
 *   - 3-button confirmations (`altText` provided) open a compact mobile bottom-sheet.
 * - On desktop (even narrow split-screen windows):
 *   - Opens the global theme-compliant `<dialog id="beaker-confirm-dialog">` in `base.html`.
 *
 * @param {string|Object} options
 * @param {string} [options.title]
 * @param {string} options.message
 * @param {string} [options.confirmText]
 * @param {string} [options.cancelText]
 * @param {string} [options.altText]
 * @param {'default'|'danger'} [options.tone='default']
 * @returns {Promise<boolean|'confirm'|'alt'|'cancel'>}
 *   Resolves to `boolean` for 2-button dialogs, or `'confirm'|'alt'|'cancel'` when `altText` is set.
 */
(function () {
  function isMobileNativeConfirm() {
    const isTouchPrimary =
      window.matchMedia("(pointer: coarse)").matches &&
      !window.matchMedia("(any-hover: hover)").matches;
    const uaDataMobile = navigator.userAgentData?.mobile === true;
    const uaMobile = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent);
    const isIPadOS =
      navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1;
    return isTouchPrimary || uaDataMobile || uaMobile || isIPadOS;
  }

  function tFallback(key, fallback) {
    if (typeof window.beakerT === "function") {
      const val = window.beakerT(key);
      if (val && val !== key) return val;
    }
    return fallback;
  }

  let activeResolve = null;

  function normalizeOptions(raw) {
    const opts = typeof raw === "string" ? { message: raw } : raw || {};
    const hasAlt = Boolean(opts.altText && String(opts.altText).trim());
    return {
      title:
        opts.title ||
        tFallback("common.confirm", "Confirm"),
      message: String(opts.message || ""),
      confirmText:
        opts.confirmText ||
        tFallback("common.confirm", "Confirm"),
      cancelText:
        opts.cancelText ||
        tFallback("common.cancel", "Cancel"),
      altText: hasAlt ? String(opts.altText).trim() : "",
      tone: opts.tone === "danger" ? "danger" : "default",
      hasAlt,
    };
  }

  window.isMobileNativeConfirm = isMobileNativeConfirm;

  window.beakerConfirm = function beakerConfirm(rawOptions) {
    const opts = normalizeOptions(rawOptions);
    const isMobile = isMobileNativeConfirm();

    // True mobile/tablet with 2 buttons -> native OS confirm()
    if (isMobile && !opts.hasAlt) {
      return Promise.resolve(Boolean(window.confirm(opts.message)));
    }

    const dialog = document.getElementById("beaker-confirm-dialog");
    if (!dialog) {
      // Fallback if DOM is not ready
      const ok = Boolean(window.confirm(opts.message));
      return Promise.resolve(opts.hasAlt ? (ok ? "confirm" : "cancel") : ok);
    }

    // If a previous confirm is somehow still open, cancel it cleanly
    if (activeResolve) {
      const prev = activeResolve;
      activeResolve = null;
      prev(opts.hasAlt ? "cancel" : false);
    }

    const titleEl = document.getElementById("beaker-confirm-title");
    const msgEl = document.getElementById("beaker-confirm-message");
    const confirmBtn = document.getElementById("beaker-confirm-ok");
    const altBtn = document.getElementById("beaker-confirm-alt");
    const cancelBtn = document.getElementById("beaker-confirm-cancel");

    if (titleEl) titleEl.textContent = opts.title;
    if (msgEl) msgEl.textContent = opts.message;
    if (confirmBtn) {
      confirmBtn.textContent = opts.confirmText;
      confirmBtn.classList.remove("btn-primary", "btn-danger");
      confirmBtn.classList.add(opts.tone === "danger" ? "btn-danger" : "btn-primary");
    }
    if (altBtn) {
      if (opts.hasAlt) {
        altBtn.textContent = opts.altText;
        altBtn.hidden = false;
        altBtn.style.display = "";
      } else {
        altBtn.textContent = "";
        altBtn.hidden = true;
        altBtn.style.display = "none";
      }
    }
    if (cancelBtn) {
      cancelBtn.textContent = opts.cancelText;
    }

    // Use compact bottom-sheet presentation on mobile when 3 options are shown
    dialog.classList.toggle("beaker-confirm-dialog--sheet", isMobile && opts.hasAlt);

    return new Promise((resolve) => {
      activeResolve = resolve;

      const finish = (outcome) => {
        if (!activeResolve) return;
        const done = activeResolve;
        activeResolve = null;
        cleanup();
        if (dialog.open) {
          dialog.close();
        }
        if (opts.hasAlt) {
          done(outcome);
        } else {
          done(outcome === "confirm");
        }
      };

      const onConfirm = () => finish("confirm");
      const onAlt = () => finish("alt");
      const onCancel = () => finish("cancel");
      const onDialogCancel = (e) => {
        e.preventDefault();
        finish("cancel");
      };
      const onBackdropClick = (e) => {
        if (e.target === dialog) {
          finish("cancel");
        }
      };

      function cleanup() {
        confirmBtn?.removeEventListener("click", onConfirm);
        altBtn?.removeEventListener("click", onAlt);
        cancelBtn?.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onDialogCancel);
        dialog.removeEventListener("click", onBackdropClick);
      }

      confirmBtn?.addEventListener("click", onConfirm);
      altBtn?.addEventListener("click", onAlt);
      cancelBtn?.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onDialogCancel);
      dialog.addEventListener("click", onBackdropClick);

      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.setAttribute("open", "open");
      }

      // Focus cancel on danger actions to prevent accidental confirmation, otherwise confirm
      requestAnimationFrame(() => {
        const target = opts.tone === "danger" ? cancelBtn || confirmBtn : confirmBtn || cancelBtn;
        target?.focus();
      });
    });
  };

  // Upgrade HTMX hx-confirm attributes to use beakerConfirm
  document.addEventListener("htmx:confirm", function (evt) {
    if (!evt.detail || !evt.detail.question) return;
    evt.preventDefault();
    const confirmOk =
      evt.detail.elt && typeof evt.detail.elt.getAttribute === "function"
        ? evt.detail.elt.getAttribute("data-confirm-ok") || ""
        : "";
    window
      .beakerConfirm({
        message: evt.detail.question,
        confirmText: confirmOk || undefined,
        tone: "danger",
      })
      .then(function (confirmed) {
        if (confirmed === true || confirmed === "confirm") {
          evt.detail.issueRequest(true);
        }
      });
  });
})();
