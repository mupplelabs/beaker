/* =========================================================================
   BEAKER Shared Studio Canvas Engine (`mode: "capture"` | `mode: "pcb_inspector"`)
   Shared Pan/Zoom, 8-Handle Bounding-Box Transform, Spotlight Dimmer,
   Normalized Cursor Crosshair, Overview | Marking Loupe, 90° Rotation,
   High-Contrast Filter, OCR Token Parser, Pill Strip & Footprint Preview.
   ========================================================================= */
(function () {
  "use strict";

  const MIN_BOX_SIZE = 0.02;

  function clampNormalizedBox(raw, minSize) {
    const effMin =
      minSize !== undefined
        ? minSize
        : (typeof window !== "undefined" && window.BEAKER_BBOX_MIN_SIZE) || MIN_BOX_SIZE;
    const minDim = Math.max(0.005, Math.min(0.5, Number(effMin) || 0.015));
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
  }

  function pointerDeltaToNormalized(
    startClientX,
    startClientY,
    clientX,
    clientY,
    startRect,
    currentRect,
    rotationDeg
  ) {
    const rect =
      currentRect && currentRect.width > 0 && currentRect.height > 0 ? currentRect : startRect;
    if (!rect || !rect.width || !rect.height) {
      return { dx: 0, dy: 0 };
    }
    const rawDx = Number(clientX) - Number(startClientX);
    const rawDy = Number(clientY) - Number(startClientY);
    const rot = (((Number(rotationDeg) || 0) % 360) + 360) % 360;
    if (rot === 90) {
      return { dx: rawDy / rect.height, dy: -rawDx / rect.width };
    }
    if (rot === 180) {
      return { dx: -rawDx / rect.width, dy: -rawDy / rect.height };
    }
    if (rot === 270) {
      return { dx: -rawDy / rect.height, dy: rawDx / rect.width };
    }
    return {
      dx: rawDx / rect.width,
      dy: rawDy / rect.height,
    };
  }

  function computeBoxTransform(startBox, mode, dxNorm, dyNorm, minSize) {
    const effMin =
      minSize !== undefined
        ? minSize
        : (typeof window !== "undefined" && window.BEAKER_BBOX_MIN_SIZE) || MIN_BOX_SIZE;
    const minDim = Math.max(0.005, Math.min(0.5, Number(effMin) || 0.015));
    const round4 = (v) => Math.round((Number(v) || 0) * 10000) / 10000;
    const base = clampNormalizedBox(startBox, minDim);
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
  }

  function computeBoxIou(a, b) {
    if (!a || !b) return 0;
    const ax0 = Number(a.xmin !== undefined ? a.xmin : a.x) || 0;
    const ay0 = Number(a.ymin !== undefined ? a.ymin : a.y) || 0;
    const ax1 = Number(a.xmax !== undefined ? a.xmax : ax0 + (Number(a.w) || 0)) || 0;
    const ay1 = Number(a.ymax !== undefined ? a.ymax : ay0 + (Number(a.h) || 0)) || 0;

    const bx0 = Number(b.xmin !== undefined ? b.xmin : b.x) || 0;
    const by0 = Number(b.ymin !== undefined ? b.ymin : b.y) || 0;
    const bx1 = Number(b.xmax !== undefined ? b.xmax : bx0 + (Number(b.w) || 0)) || 0;
    const by1 = Number(b.ymax !== undefined ? b.ymax : by0 + (Number(b.h) || 0)) || 0;

    const ix0 = Math.max(ax0, bx0);
    const iy0 = Math.max(ay0, by0);
    const ix1 = Math.min(ax1, bx1);
    const iy1 = Math.min(ay1, by1);
    const iw = Math.max(0, ix1 - ix0);
    const ih = Math.max(0, iy1 - iy0);
    const inter = iw * ih;
    if (inter <= 0) return 0;
    const areaA = Math.max(1e-6, (ax1 - ax0) * (ay1 - ay0));
    const areaB = Math.max(1e-6, (bx1 - bx0) * (by1 - by0));
    return inter / Math.max(1e-6, areaA + areaB - inter);
  }

  function clientPointToStageNormalized(clientX, clientY, rect, rotationDeg) {
    if (!rect || !rect.width || !rect.height) return null;
    const sx = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    const sy = Math.max(0, Math.min(1, (clientY - rect.top) / rect.height));
    const rot = (((Number(rotationDeg) || 0) % 360) + 360) % 360;
    if (rot === 90) return { x: sy, y: 1 - sx };
    if (rot === 180) return { x: 1 - sx, y: 1 - sy };
    if (rot === 270) return { x: 1 - sy, y: sx };
    return { x: sx, y: sy };
  }

  function scoreOcrToken(tok, isExpanded = false) {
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
  }

  function parseOcrTokens(rawText, options = {}) {
    const allowPinTokens = Boolean(options && options.allowPinTokens);
    const minLen = Number(options && options.minLength) || 3;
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
      if (!cleanVal || cleanVal.length < minLen) return;
      const norm = cleanVal.toUpperCase();
      if (!allowPinTokens && pinoutNoise.has(norm)) return;
      if (!allowPinTokens && /^(?:GPIO\d{1,2}|IO\d{1,2}|D1[0-9]|D[2-5][0-9]|A1[0-5]|PIN\d{1,2})$/i.test(cleanVal)) {
        return;
      }
      if (!seen.has(norm)) {
        seen.add(norm);
        candidates.push({
          tok: cleanVal,
          score: scoreOcrToken(cleanVal, isExpanded),
          order: seq++,
        });
      }
    };

    rawParts.forEach((part) => {
      let trimmed = part.replace(/^[,;|()[\]]+|[,;|()[\]]+$/g, "").trim();
      if (!trimmed) return;
      if (/^[A-Za-z][A-Za-z0-9_/-]*:$/.test(trimmed)) return;
      trimmed = trimmed.replace(
        /^(?:MODEL|VERSION|VER|REV|ID|FCC[-_]?ID|CMIIT[-_]?ID|VENDOR|MFR|ISM|PA|TYPE|P\/?N|S\/?N):+/i,
        ""
      );
      const cleanTok = trimmed.replace(/^[,;|:()[\]]+|[,;|:()[\]]+$/g, "").trim();
      if (!cleanTok || cleanTok.length < minLen) return;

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
  }

  function computeLoupeMetrics(params = {}) {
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
  }

  function renderHeaderMiniCrop(canvas, img, box, cssSize = 54, placeholderLabel = "#") {
    if (!canvas) return;
    const dpr = Math.min((typeof window !== "undefined" && window.devicePixelRatio) || 1, 2);
    const pxSize = Math.round(cssSize * dpr);
    canvas.width = pxSize;
    canvas.height = pxSize;
    canvas.style.width = `${cssSize}px`;
    canvas.style.height = `${cssSize}px`;

    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.clearRect(0, 0, pxSize, pxSize);

    const iw = img && (img.naturalWidth || img.width);
    const ih = img && (img.naturalHeight || img.height);
    if (!img || !iw || !ih) {
      ctx.fillStyle = "#0b253c";
      ctx.fillRect(0, 0, pxSize, pxSize);
      ctx.fillStyle = "#e2e8f0";
      ctx.font = `bold ${Math.round(11 * dpr)}px monospace`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(String(placeholderLabel || "#").slice(0, 7), pxSize / 2, pxSize / 2);
      return;
    }

    const effBox = box || { xmin: 0, ymin: 0, xmax: 1, ymax: 1 };
    const xmin = Math.max(0, Math.min(1, Number(effBox.xmin) || 0));
    const ymin = Math.max(0, Math.min(1, Number(effBox.ymin) || 0));
    const xmax = Math.max(xmin + 0.015, Math.min(1, Number(effBox.xmax) || 1));
    const ymax = Math.max(ymin + 0.015, Math.min(1, Number(effBox.ymax) || 1));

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

    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    const scale = Math.min(pxSize / sw, pxSize / sh);
    const dw = Math.max(1, Math.round(sw * scale));
    const dh = Math.max(1, Math.round(sh * scale));
    const dx = Math.round((pxSize - dw) / 2);
    const dy = Math.round((pxSize - dh) / 2);
    ctx.drawImage(img, sx, sy, sw, sh, dx, dy, dw, dh);
  }

  function renderMacroLoupeCanvas(canvas, img, box, stageW, stageH, rotationDeg) {
    if (!canvas || !img || !box) return null;
    const iw = img.naturalWidth || img.width;
    const ih = img.naturalHeight || img.height;
    if (!iw || !ih) return null;

    const metrics = computeLoupeMetrics({
      iw,
      ih,
      stageW,
      stageH,
      box,
      rotationDeg,
    });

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
    if (!ctx) return metrics;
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
    return metrics;
  }

  async function resolveFootprintPreview(identifier, allowSearchFallback = true) {
    const clean = String(identifier || "").trim();
    if (!clean) {
      return { found: false, id: "", imageUrl: "", library: "" };
    }
    try {
      const res = await fetch(`/api/footprints/resolve?id=${encodeURIComponent(clean)}`);
      if (res.ok) {
        const data = await res.json();
        if (data && data.found && data.footprint) {
          return {
            found: true,
            id: data.footprint.id || clean,
            imageUrl: data.footprint.image_url || "",
            library: data.footprint.library || "",
          };
        }
      }
      if (allowSearchFallback) {
        const q = clean.includes(":") ? clean.split(":")[1] : clean;
        const sRes = await fetch(`/api/footprints/search?q=${encodeURIComponent(q)}&limit=1`);
        if (sRes.ok) {
          const sData = await sRes.json();
          const hit = sData && Array.isArray(sData.footprints) ? sData.footprints[0] : null;
          if (hit) {
            return {
              found: true,
              id: hit.id || clean,
              imageUrl: hit.image_url || "",
              library: hit.library || "",
            };
          }
        }
      }
    } catch (_e) {
      // Offline or aborted; gracefully ignore
    }
    return { found: false, id: clean, imageUrl: "", library: "" };
  }

  function createStudioLoupeMixin(options = {}) {
    const mode = options.mode || "capture";
    return {
      studioMode: mode,
      stageViewMode: "overview",
      macroRotation: 0,
      macroHighContrast: false,
      loupeZoomFactor: 1,
      loupePanX: 0,
      loupePanY: 0,
      loupeBaseFitScale: 1,
      loupeCropFitScale: 1,
      loupeBaseCssW: 0,
      loupeBaseCssH: 0,
      loupeIsPanning: false,
      loupeAnimating: false,
      loupeAnimTimer: null,
      loupePointers: null,
      loupeDragStart: null,
      loupePinchStart: null,
      stageViewport: {
        zoomScale: 1,
        panRatioX: 0,
        panRatioY: 0,
        focusedBoxIdx: null,
        groupCursorMap: {},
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

        if (
          Math.abs(nextFactor - 1) <= 0.005 &&
          Math.abs(this.loupePanX) <= 0.5 &&
          Math.abs(this.loupePanY) <= 0.5
        ) {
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
        this.zoomLoupeAboutPoint(
          (Number(this.loupeZoomFactor) || 1) * step,
          stageW / 2,
          stageH / 2,
          true
        );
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
          this.zoomLoupeAboutPoint(
            nextFactor,
            this.loupePinchStart.midX,
            this.loupePinchStart.midY,
            false
          );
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

      scrollActivePillIntoView(selector) {
        const track = this.$refs && this.$refs.selectionPillsTrack;
        if (!track || typeof track.querySelector !== "function") return;
        const target = track.querySelector(selector);
        if (!target || typeof target.getBoundingClientRect !== "function") return;
        const tr = track.getBoundingClientRect();
        const pr = target.getBoundingClientRect();
        if (pr.left < tr.left || pr.right > tr.right) {
          if (typeof target.scrollIntoView === "function") {
            target.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
          }
        }
      },
    };
  }

  window.BeakerStudioCanvas = {
    MIN_BOX_SIZE,
    clampNormalizedBox,
    pointerDeltaToNormalized,
    computeBoxTransform,
    computeBoxIou,
    clientPointToStageNormalized,
    scoreOcrToken,
    parseOcrTokens,
    computeLoupeMetrics,
    renderHeaderMiniCrop,
    renderMacroLoupeCanvas,
    resolveFootprintPreview,
    createStudioLoupeMixin,
  };
})();
