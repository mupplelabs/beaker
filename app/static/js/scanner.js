(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.BeakerScanner = api;
    if (typeof window !== "undefined") {
      root.openScanner = api.openScanner;
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const PONYFILL_URL = "/static/vendor/barcode-detector/ponyfill.mjs";
  const WASM_URL = "/static/vendor/barcode-detector/zxing_reader.wasm";
  const REQUIRED_FORMATS = ["qr_code", "ean_13", "ean_8"];
  const DESIRED_FORMATS = ["qr_code", "ean_13", "ean_8", "upc_a", "code_128"];
  const QR_FORMATS = ["qr_code"];
  const BARCODE_FORMATS = ["ean_13", "ean_8"];
  const DEFAULT_ROI_WIDTH_RATIO = 0.85;
  const DEFAULT_ROI_HEIGHT_RATIO = 0.28;
  const QR_ROI_SIZE_RATIO = 0.64;
  const DEFAULT_CONSENSUS_WINDOW_MS = 800;

  const detectorCache = new Map();

  function normalizeMode(mode) {
    if (mode === "qr") return "qr";
    if (mode === "auto") return "auto";
    return "barcode";
  }

  function getFormatsForMode(mode) {
    const normalized = normalizeMode(mode);
    if (normalized === "qr") return QR_FORMATS.slice();
    if (normalized === "barcode") return BARCODE_FORMATS.slice();
    return DESIRED_FORMATS.slice();
  }

  /**
   * Validate a 13-digit EAN-13 / ISBN-13 string using the standard modulo-10 check digit.
   * @param {string} code
   * @returns {boolean}
   */
  function isValidEan13(code) {
    if (typeof code !== "string" || !/^\d{13}$/.test(code)) {
      return false;
    }
    let sum = 0;
    for (let i = 0; i < 12; i += 1) {
      const digit = code.charCodeAt(i) - 48;
      sum += i % 2 === 0 ? digit : digit * 3;
    }
    const expected = (10 - (sum % 10)) % 10;
    const actual = code.charCodeAt(12) - 48;
    return expected === actual;
  }

  /**
   * Compute centered horizontal ROI crop rectangle for a video frame.
   * @param {number} videoWidth
   * @param {number} videoHeight
   * @param {number} [widthRatio=0.85]
   * @param {number} [heightRatio=0.28]
   * @returns {{ sx: number, sy: number, sw: number, sh: number }}
   */
  function computeCropRect(
    videoWidth,
    videoHeight,
    widthRatio = DEFAULT_ROI_WIDTH_RATIO,
    heightRatio = DEFAULT_ROI_HEIGHT_RATIO
  ) {
    const w = Math.max(1, Number(videoWidth) || 0);
    const h = Math.max(1, Number(videoHeight) || 0);
    const sw = Math.max(1, Math.round(w * widthRatio));
    const sh = Math.max(1, Math.round(h * heightRatio));
    const sx = Math.max(0, Math.round((w - sw) / 2));
    const sy = Math.max(0, Math.round((h - sh) / 2));
    return { sx, sy, sw, sh };
  }

  /**
   * Compute centered square ROI crop rectangle (~64% of smaller video edge) for QR mode.
   * @param {number} videoWidth
   * @param {number} videoHeight
   * @param {number} [sizeRatio=0.64]
   * @returns {{ sx: number, sy: number, sw: number, sh: number }}
   */
  function computeSquareCropRect(
    videoWidth,
    videoHeight,
    sizeRatio = QR_ROI_SIZE_RATIO
  ) {
    const w = Math.max(1, Number(videoWidth) || 0);
    const h = Math.max(1, Number(videoHeight) || 0);
    const side = Math.max(1, Math.round(Math.min(w, h) * sizeRatio));
    const sx = Math.max(0, Math.round((w - side) / 2));
    const sy = Math.max(0, Math.round((h - side) / 2));
    return { sx, sy, sw: side, sh: side };
  }

  /**
   * Compute centered ROI crop rectangle for a given scanner mode ("qr" | "barcode").
   * @param {number} videoWidth
   * @param {number} videoHeight
   * @param {string} [mode="barcode"]
   * @param {{ widthRatio?: number, heightRatio?: number, qrSizeRatio?: number }} [options]
   * @returns {{ sx: number, sy: number, sw: number, sh: number }}
   */
  function computeCropRectForMode(videoWidth, videoHeight, mode = "barcode", options = {}) {
    if (normalizeMode(mode) === "qr") {
      return computeSquareCropRect(
        videoWidth,
        videoHeight,
        options.qrSizeRatio || QR_ROI_SIZE_RATIO
      );
    }
    return computeCropRect(
      videoWidth,
      videoHeight,
      options.widthRatio || DEFAULT_ROI_WIDTH_RATIO,
      options.heightRatio || DEFAULT_ROI_HEIGHT_RATIO
    );
  }

  /**
   * Track barcode detections for 1-frame QR acceptance and 2-frame 1D consensus.
   * @param {number} [windowMs=800]
   */
  function createConsensusTracker(windowMs = DEFAULT_CONSENSUS_WINDOW_MS) {
    let lastValue = null;
    let lastFormat = null;
    let lastTimestamp = 0;

    return {
      reset() {
        lastValue = null;
        lastFormat = null;
        lastTimestamp = 0;
      },
      /**
       * Evaluate a single decoded barcode candidate.
       * @param {string} rawValue
       * @param {string} format
       * @param {number} [now=Date.now()]
       * @returns {{ code: string, format: string } | null}
       */
      evaluate(rawValue, format, now = Date.now()) {
        const value = String(rawValue || "").trim();
        const fmt = String(format || "").toLowerCase();
        if (!value) {
          return null;
        }
        if (fmt === "ean_13" && !isValidEan13(value)) {
          return null;
        }
        if (fmt === "qr_code") {
          this.reset();
          return { code: value, format: fmt };
        }
        if (lastValue === value && lastFormat === fmt && now - lastTimestamp <= windowMs) {
          this.reset();
          return { code: value, format: fmt };
        }
        lastValue = value;
        lastFormat = fmt;
        lastTimestamp = now;
        return null;
      },
    };
  }

  /**
   * Initialize native BarcodeDetector if it supports all requested formats,
   * otherwise load the locally hosted zxing-wasm ponyfill.
   * @param {string[]} [formats]
   * @returns {Promise<any>}
   */
  async function getDetector(formats) {
    const requested =
      Array.isArray(formats) && formats.length > 0 ? formats.slice() : DESIRED_FORMATS.slice();
    const cacheKey = requested.join(",");
    if (detectorCache.has(cacheKey)) {
      return detectorCache.get(cacheKey);
    }
    const promise = (async () => {
      if (
        typeof window !== "undefined" &&
        typeof window.BarcodeDetector === "function" &&
        typeof window.BarcodeDetector.getSupportedFormats === "function"
      ) {
        try {
          const supported = await window.BarcodeDetector.getSupportedFormats();
          const hasRequested = requested.every((f) => supported.includes(f));
          if (hasRequested) {
            return new window.BarcodeDetector({ formats: requested });
          }
        } catch (_err) {
          // Fall through to local WASM ponyfill
        }
      }

      const mod = await import(PONYFILL_URL);
      if (typeof mod.setZXingModuleOverrides === "function") {
        mod.setZXingModuleOverrides({
          locateFile: (path) => {
            if (String(path).endsWith(".wasm")) {
              return WASM_URL;
            }
            return `/static/vendor/barcode-detector/${path}`;
          },
        });
      }
      return new mod.BarcodeDetector({ formats: requested });
    })().catch((err) => {
      detectorCache.delete(cacheKey);
      throw err;
    });

    detectorCache.set(cacheKey, promise);
    return promise;
  }

  function createOffscreenCropCanvas(width, height) {
    if (typeof OffscreenCanvas !== "undefined") {
      return new OffscreenCanvas(width, height);
    }
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    return canvas;
  }

  function syncOverlayMode(containerEl, mode) {
    if (!containerEl) return;
    const normalized = normalizeMode(mode);
    containerEl.dataset.scanMode = normalized;
    const box = containerEl.querySelector(".beaker-scan-box");
    if (box) {
      box.classList.toggle("is-qr", normalized === "qr");
    }
  }

  function ensureScanElements(containerEl, mode) {
    containerEl.classList.add("beaker-scan-viewport");
    let video = containerEl.querySelector("video");
    if (!video) {
      video = document.createElement("video");
      containerEl.appendChild(video);
    }
    video.classList.add("beaker-scan-video");
    video.setAttribute("playsinline", "");
    video.playsInline = true;
    video.setAttribute("muted", "");
    video.muted = true;
    video.setAttribute("autoplay", "");
    video.autoplay = true;

    let overlay = containerEl.querySelector(".beaker-scan-overlay");
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.className = "beaker-scan-overlay";
      const box = document.createElement("div");
      box.className = "beaker-scan-box";
      for (const pos of ["is-tl", "is-tr", "is-bl", "is-br"]) {
        const corner = document.createElement("span");
        corner.className = `beaker-scan-corner ${pos}`;
        box.appendChild(corner);
      }
      overlay.appendChild(box);
      containerEl.appendChild(overlay);
    }
    syncOverlayMode(containerEl, mode);

    return { video, overlay };
  }

  /**
   * Create and manage a camera barcode scanner session inside a DOM container.
   * @param {string|HTMLElement} container
   * @param {{ onDetected: (code: string, format: string) => void | Promise<void>, mode?: "qr" | "barcode" | "auto", widthRatio?: number, heightRatio?: number, qrSizeRatio?: number, consensusWindowMs?: number }} options
   */
  function createSession(container, options) {
    const opts = options || {};
    const widthRatio = opts.widthRatio || DEFAULT_ROI_WIDTH_RATIO;
    const heightRatio = opts.heightRatio || DEFAULT_ROI_HEIGHT_RATIO;
    const qrSizeRatio = opts.qrSizeRatio || QR_ROI_SIZE_RATIO;
    const tracker = createConsensusTracker(opts.consensusWindowMs || DEFAULT_CONSENSUS_WINDOW_MS);

    let currentMode = normalizeMode(opts.mode || "barcode");
    let currentDetectorPromise = null;
    let active = false;
    let sessionRunId = 0;
    let rafId = null;
    let stream = null;
    let videoEl = null;
    let cropCanvas = null;
    let cropCtx = null;

    function resolveContainerEl() {
      return typeof container === "string" ? document.getElementById(container) : container;
    }

    function setMode(nextMode) {
      const normalized = normalizeMode(nextMode);
      const changed = normalized !== currentMode;
      currentMode = normalized;
      if (changed || !currentDetectorPromise) {
        tracker.reset();
        currentDetectorPromise = getDetector(getFormatsForMode(currentMode));
      }
      syncOverlayMode(resolveContainerEl(), currentMode);
      return currentMode;
    }

    function getMode() {
      return currentMode;
    }

    async function start() {
      if (active) return;
      const myRunId = ++sessionRunId;
      const containerEl = resolveContainerEl();
      if (!containerEl) {
        throw new Error("Scanner container not found");
      }
      if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
        throw new Error("Camera API unavailable");
      }

      currentDetectorPromise = getDetector(getFormatsForMode(currentMode));
      await currentDetectorPromise;
      if (myRunId !== sessionRunId) return;

      const { video } = ensureScanElements(containerEl, currentMode);
      videoEl = video;

      let acquiredStream = null;
      try {
        acquiredStream = await navigator.mediaDevices.getUserMedia({
          video: {
            facingMode: "environment",
            width: { ideal: 1920 },
            height: { ideal: 1080 },
          },
          audio: false,
        });
      } catch (_highResErr) {
        acquiredStream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: "environment" },
          audio: false,
        });
      }

      if (myRunId !== sessionRunId) {
        if (acquiredStream) {
          acquiredStream.getTracks().forEach((t) => {
            try { t.stop(); } catch (_err) {}
          });
        }
        return;
      }

      stream = acquiredStream;
      videoEl.srcObject = stream;
      await videoEl.play();
      if (myRunId !== sessionRunId) {
        await stop();
        return;
      }
      active = true;
      tracker.reset();

      const scanFrame = async () => {
        if (!active || !videoEl) return;
        const frameMode = currentMode;
        const allowedFormats = getFormatsForMode(frameMode);
        const detectorPromise = currentDetectorPromise || getDetector(allowedFormats);
        try {
          const detector = await detectorPromise;
          if (!active || !videoEl || frameMode !== currentMode) {
            if (active) rafId = window.requestAnimationFrame(scanFrame);
            return;
          }
          if (videoEl.readyState >= 2 && videoEl.videoWidth > 0 && videoEl.videoHeight > 0) {
            const { sx, sy, sw, sh } = computeCropRectForMode(
              videoEl.videoWidth,
              videoEl.videoHeight,
              frameMode,
              { widthRatio, heightRatio, qrSizeRatio }
            );
            if (!cropCanvas) {
              cropCanvas = createOffscreenCropCanvas(sw, sh);
              cropCtx = cropCanvas.getContext("2d", { willReadFrequently: false });
            } else if (cropCanvas.width !== sw || cropCanvas.height !== sh) {
              cropCanvas.width = sw;
              cropCanvas.height = sh;
            }
            if (cropCtx) {
              cropCtx.drawImage(videoEl, sx, sy, sw, sh, 0, 0, sw, sh);
              const barcodes = await detector.detect(cropCanvas);
              if (active && frameMode === currentMode && Array.isArray(barcodes) && barcodes.length > 0) {
                for (const item of barcodes) {
                  const fmt = String(item.format || "").toLowerCase();
                  if (!allowedFormats.includes(fmt)) continue;
                  const match = tracker.evaluate(item.rawValue, fmt);
                  if (match && typeof opts.onDetected === "function") {
                    await opts.onDetected(match.code, match.format);
                    break;
                  }
                }
              }
            }
          }
        } catch (_err) {
          // Ignore transient frame decode errors
        }
        if (active) {
          rafId = window.requestAnimationFrame(scanFrame);
        }
      };

      rafId = window.requestAnimationFrame(scanFrame);
    }

    async function stop() {
      sessionRunId += 1;
      active = false;
      if (rafId !== null && typeof window !== "undefined") {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      if (stream) {
        stream.getTracks().forEach((t) => {
          try {
            t.stop();
          } catch (_err) {
            // Ignore track stop errors
          }
        });
        stream = null;
      }
      if (videoEl) {
        try {
          videoEl.pause();
        } catch (_err) {
          // Ignore pause errors
        }
        videoEl.srcObject = null;
      }
      tracker.reset();
    }

    return { start, stop, setMode, getMode };
  }

  /**
   * Open the unified global scanner modal.
   * @param {{ mode?: "qr" | "barcode", targetInput?: string | HTMLElement, onScan?: (code: string, format: string) => void | Promise<void>, autoStart?: boolean }} [options]
   */
  function openScanner(options) {
    if (typeof window === "undefined") return;
    const opts = options && typeof options === "object" ? options : {};
    window.dispatchEvent(new CustomEvent("open-qr-modal", { detail: opts }));
  }

  return {
    PONYFILL_URL,
    WASM_URL,
    REQUIRED_FORMATS,
    QR_FORMATS,
    BARCODE_FORMATS,
    DEFAULT_ROI_WIDTH_RATIO,
    DEFAULT_ROI_HEIGHT_RATIO,
    QR_ROI_SIZE_RATIO,
    DEFAULT_CONSENSUS_WINDOW_MS,
    isValidEan13,
    getFormatsForMode,
    computeCropRect,
    computeSquareCropRect,
    computeCropRectForMode,
    createConsensusTracker,
    getDetector,
    createSession,
    openScanner,
  };
});
