(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.BeakerScanner = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const PONYFILL_URL = "/static/vendor/barcode-detector/ponyfill.mjs";
  const WASM_URL = "/static/vendor/barcode-detector/zxing_reader.wasm";
  const REQUIRED_FORMATS = ["qr_code", "ean_13", "ean_8"];
  const DESIRED_FORMATS = ["qr_code", "ean_13", "ean_8", "upc_a", "code_128"];
  const DEFAULT_ROI_WIDTH_RATIO = 0.85;
  const DEFAULT_ROI_HEIGHT_RATIO = 0.28;
  const DEFAULT_CONSENSUS_WINDOW_MS = 800;

  let cachedDetectorPromise = null;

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
   * Initialize native BarcodeDetector if it supports all required formats,
   * otherwise load the locally hosted zxing-wasm ponyfill.
   * @returns {Promise<any>}
   */
  async function getDetector() {
    if (cachedDetectorPromise) {
      return cachedDetectorPromise;
    }
    cachedDetectorPromise = (async () => {
      if (
        typeof window !== "undefined" &&
        typeof window.BarcodeDetector === "function" &&
        typeof window.BarcodeDetector.getSupportedFormats === "function"
      ) {
        try {
          const supported = await window.BarcodeDetector.getSupportedFormats();
          const hasRequired = REQUIRED_FORMATS.every((f) => supported.includes(f));
          if (hasRequired) {
            const formats = DESIRED_FORMATS.filter((f) => supported.includes(f));
            return new window.BarcodeDetector({ formats });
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
      return new mod.BarcodeDetector({ formats: DESIRED_FORMATS });
    })().catch((err) => {
      cachedDetectorPromise = null;
      throw err;
    });

    return cachedDetectorPromise;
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

  function ensureScanElements(containerEl) {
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
      overlay.appendChild(box);
      containerEl.appendChild(overlay);
    }

    return { video, overlay };
  }

  /**
   * Create and manage a camera barcode scanner session inside a DOM container.
   * @param {string|HTMLElement} container
   * @param {{ onDetected: (code: string, format: string) => void | Promise<void>, widthRatio?: number, heightRatio?: number, consensusWindowMs?: number }} options
   */
  function createSession(container, options) {
    const opts = options || {};
    const widthRatio = opts.widthRatio || DEFAULT_ROI_WIDTH_RATIO;
    const heightRatio = opts.heightRatio || DEFAULT_ROI_HEIGHT_RATIO;
    const tracker = createConsensusTracker(opts.consensusWindowMs || DEFAULT_CONSENSUS_WINDOW_MS);

    let active = false;
    let rafId = null;
    let stream = null;
    let videoEl = null;
    let cropCanvas = null;
    let cropCtx = null;

    async function start() {
      if (active) return;
      const containerEl =
        typeof container === "string" ? document.getElementById(container) : container;
      if (!containerEl) {
        throw new Error("Scanner container not found");
      }
      if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
        throw new Error("Camera API unavailable");
      }

      const detector = await getDetector();
      const { video } = ensureScanElements(containerEl);
      videoEl = video;

      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: {
            facingMode: "environment",
            width: { ideal: 1920 },
            height: { ideal: 1080 },
          },
          audio: false,
        });
      } catch (_highResErr) {
        stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: "environment" },
          audio: false,
        });
      }

      videoEl.srcObject = stream;
      await videoEl.play();
      active = true;
      tracker.reset();

      const scanFrame = async () => {
        if (!active || !videoEl) return;
        try {
          if (videoEl.readyState >= 2 && videoEl.videoWidth > 0 && videoEl.videoHeight > 0) {
            const { sx, sy, sw, sh } = computeCropRect(
              videoEl.videoWidth,
              videoEl.videoHeight,
              widthRatio,
              heightRatio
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
              if (active && Array.isArray(barcodes) && barcodes.length > 0) {
                for (const item of barcodes) {
                  const match = tracker.evaluate(item.rawValue, item.format);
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
      active = false;
      if (rafId !== null && typeof window !== "undefined") {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      if (stream) {
        for (const track of stream.getTracks()) {
          try {
            track.stop();
          } catch (_err) {
            // Ignore track stop errors
          }
        }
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

    return { start, stop };
  }

  return {
    PONYFILL_URL,
    WASM_URL,
    REQUIRED_FORMATS,
    DEFAULT_ROI_WIDTH_RATIO,
    DEFAULT_ROI_HEIGHT_RATIO,
    DEFAULT_CONSENSUS_WINDOW_MS,
    isValidEan13,
    computeCropRect,
    createConsensusTracker,
    getDetector,
    createSession,
  };
});
