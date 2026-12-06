/* =========================================================================
   Client-Side Axial Resistor Body Detector & IEC 60062 Color-Band Scanner
   Ported from mupplelabs/PartLens (Stage 0 + Stage 3) for BEAKER (/items/capture)
   100% offline, zero external dependencies.
   ========================================================================= */

(function (root, factory) {
  const exported = factory(root);
  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  if (root) {
    root.BeakerResistorScanner = exported;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (root) {
  "use strict";

  const IEC_COLORS = [
    { key: "black", labelEn: "Black", labelDe: "Schwarz", digit: 0, mult: 1, tol: null, hex: "#18181b", rgb: [25, 25, 28] },
    { key: "brown", labelEn: "Brown", labelDe: "Braun", digit: 1, mult: 10, tol: "±1%", hex: "#7c3f1c", rgb: [124, 63, 28] },
    { key: "red", labelEn: "Red", labelDe: "Rot", digit: 2, mult: 100, tol: "±2%", hex: "#dc2626", rgb: [210, 34, 34] },
    { key: "orange", labelEn: "Orange", labelDe: "Orange", digit: 3, mult: 1e3, tol: null, hex: "#ea580c", rgb: [234, 98, 18] },
    { key: "yellow", labelEn: "Yellow", labelDe: "Gelb", digit: 4, mult: 1e4, tol: null, hex: "#facc15", rgb: [242, 204, 15] },
    { key: "green", labelEn: "Green", labelDe: "Grün", digit: 5, mult: 1e5, tol: "±0.5%", hex: "#16a34a", rgb: [22, 163, 74] },
    { key: "blue", labelEn: "Blue", labelDe: "Blau", digit: 6, mult: 1e6, tol: "±0.25%", hex: "#2563eb", rgb: [37, 99, 235] },
    { key: "violet", labelEn: "Violet", labelDe: "Violett", digit: 7, mult: 1e7, tol: "±0.1%", hex: "#9333ea", rgb: [128, 42, 168] },
    { key: "grey", labelEn: "Grey", labelDe: "Grau", digit: 8, mult: 1e8, tol: "±0.05%", hex: "#64748b", rgb: [110, 118, 130] },
    { key: "white", labelEn: "White", labelDe: "Weiß", digit: 9, mult: 1e9, tol: null, hex: "#f8fafc", rgb: [245, 245, 248] },
    { key: "gold", labelEn: "Gold", labelDe: "Gold", digit: null, mult: 0.1, tol: "±5%", hex: "#ca8a04", rgb: [201, 158, 42] },
    { key: "silver", labelEn: "Silver", labelDe: "Silber", digit: null, mult: 0.01, tol: "±10%", hex: "#94a3b8", rgb: [175, 182, 192] },
  ];

  const COLOR_BY_KEY = Object.fromEntries(IEC_COLORS.map((c) => [c.key, c]));

  const E24_BASE = [
    1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
    3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
  ];

  const E96_BASE = [
    1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30,
    1.33, 1.37, 1.40, 1.43, 1.47, 1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74,
    1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21, 2.26, 2.32,
    2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09,
    3.16, 3.24, 3.32, 3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12,
    4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99, 5.11, 5.23, 5.36, 5.49,
    5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32,
    7.50, 7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76,
  ];

  const DEFAULT_AXIAL_FOOTPRINT = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal";

  function rgbToHsv(r, g, b) {
    const rn = r / 255;
    const gn = g / 255;
    const bn = b / 255;
    const max = Math.max(rn, gn, bn);
    const min = Math.min(rn, gn, bn);
    const d = max - min;
    let h = 0;
    const s = max === 0 ? 0 : d / max;
    const v = max;
    if (max !== min) {
      switch (max) {
        case rn:
          h = (gn - bn) / d + (gn < bn ? 6 : 0);
          break;
        case gn:
          h = (bn - rn) / d + 2;
          break;
        case bn:
          h = (rn - gn) / d + 4;
          break;
      }
      h *= 60;
    }
    return [h, s, v];
  }

  function classifyHsvBand(rgb, isToleranceSlot = false) {
    const [r, g, b] = rgb;
    const [h, s, v] = rgbToHsv(r, g, b);

    if (v < 0.22) return COLOR_BY_KEY.black;

    if (s < 0.18) {
      if (v > 0.82) return COLOR_BY_KEY.white;
      if (isToleranceSlot) return COLOR_BY_KEY.silver;
      return COLOR_BY_KEY.grey;
    }

    if (isToleranceSlot && h >= 22 && h <= 54 && s < 0.82) {
      return COLOR_BY_KEY.gold;
    }

    if (h >= 342 || h < 13) {
      if (v < 0.48) return COLOR_BY_KEY.brown;
      return COLOR_BY_KEY.red;
    }
    if (h >= 13 && h < 25) {
      if (v < 0.58 || s < 0.58) return COLOR_BY_KEY.brown;
      return COLOR_BY_KEY.orange;
    }
    if (h >= 25 && h < 42) {
      if (isToleranceSlot) return COLOR_BY_KEY.gold;
      if (v < 0.58) return COLOR_BY_KEY.brown;
      return COLOR_BY_KEY.orange;
    }
    if (h >= 42 && h < 68) {
      if (isToleranceSlot || (s < 0.78 && v < 0.84)) return COLOR_BY_KEY.gold;
      return COLOR_BY_KEY.yellow;
    }
    if (h >= 68 && h < 165) return COLOR_BY_KEY.green;
    if (h >= 165 && h < 255) return COLOR_BY_KEY.blue;
    if (h >= 255 && h < 342) return COLOR_BY_KEY.violet;

    return COLOR_BY_KEY.brown;
  }

  function formatOhms(ohms) {
    if (!Number.isFinite(ohms) || ohms < 0) return "0 Ω";
    if (ohms >= 1e9) return `${+(ohms / 1e9).toFixed(2)} GΩ`;
    if (ohms >= 1e6) return `${+(ohms / 1e6).toFixed(2)} MΩ`;
    if (ohms >= 1e3) return `${+(ohms / 1e3).toFixed(2)} kΩ`;
    if (ohms < 10) return `${+ohms.toFixed(2)} Ω`;
    return `${+ohms.toFixed(1)} Ω`;
  }

  function formatAsciiOhms(ohms) {
    return formatOhms(ohms).replace("Ω", "Ohm");
  }

  function formatMultiplier(mult) {
    if (mult >= 1e9) return "×1G";
    if (mult >= 1e6) return `×${mult / 1e6}M`;
    if (mult >= 1e3) return `×${mult / 1e3}k`;
    return `×${mult}`;
  }

  function parseResistanceString(raw) {
    if (!raw) return null;
    const cleaned = String(raw)
      .trim()
      .replace(/±\s*\d+(?:[.,]\d+)?\s*%/g, "")
      .replace(",", ".")
      .replace(/ohms?|Ω/gi, "")
      .trim();
    if (!cleaned) return null;

    const rMatch = cleaned.match(/^(\d*)([rRkKmMgG])(\d+)$/);
    if (rMatch) {
      const whole = rMatch[1] ? parseInt(rMatch[1], 10) : 0;
      const frac = parseFloat(`0.${rMatch[3]}`);
      const u = rMatch[2].toLowerCase();
      const scale = u === "g" ? 1e9 : u === "m" ? 1e6 : u === "k" ? 1e3 : 1;
      return (whole + frac) * scale;
    }

    const suffixMatch = cleaned.match(/^(\d+(?:\.\d+)?)\s*([rRkKmMgG])?/);
    if (suffixMatch) {
      const val = parseFloat(suffixMatch[1]);
      if (!Number.isFinite(val)) return null;
      const u = (suffixMatch[2] || "r").toLowerCase();
      const scale = u === "g" ? 1e9 : u === "m" ? 1e6 : u === "k" ? 1e3 : 1;
      return val * scale;
    }
    return null;
  }

  function getSlotType(bandMode, slotIndex) {
    if (bandMode === 5) {
      if (slotIndex <= 2) return "digit";
      if (slotIndex === 3) return "mult";
      return "tol";
    }
    if (slotIndex <= 1) return "digit";
    if (slotIndex === 2) return "mult";
    return "tol";
  }

  function isColorValidForSlot(colorKey, bandMode, slotIndex) {
    const c = COLOR_BY_KEY[colorKey];
    if (!c) return false;
    const st = getSlotType(bandMode, slotIndex);
    if (st === "digit") {
      if (slotIndex === 0 && c.key === "black") return false;
      return c.digit !== null;
    }
    if (st === "mult") return c.mult !== null;
    return c.tol !== null;
  }

  function sanitizeBands(bands, bandMode = 4, bodyType = null) {
    const mode = bandMode === 5 ? 5 : 4;
    const src = Array.isArray(bands) ? bands.slice() : [];
    if (mode === 5) {
      const b0 = isColorValidForSlot(src[0], 5, 0) ? src[0] : "yellow";
      const b1 = isColorValidForSlot(src[1], 5, 1) ? src[1] : "violet";
      const b2 = isColorValidForSlot(src[2], 5, 2) ? src[2] : "black";
      const b3 = isColorValidForSlot(src[3], 5, 3) ? src[3] : "orange";
      const defaultTol = bodyType === "carbon" ? "gold" : "brown";
      const b4 = isColorValidForSlot(src[4], 5, 4) ? src[4] : defaultTol;
      return [b0, b1, b2, b3, b4];
    }
    const b0 = isColorValidForSlot(src[0], 4, 0) ? src[0] : "yellow";
    const b1 = isColorValidForSlot(src[1], 4, 1) ? src[1] : "violet";
    const b2 = isColorValidForSlot(src[2], 4, 2) ? src[2] : "red";
    const b3 = isColorValidForSlot(src[3], 4, 3) ? src[3] : "gold";
    const b4 = COLOR_BY_KEY[src[4]]?.tol ? src[4] : "brown";
    return [b0, b1, b2, b3, b4];
  }

  function findNearestESeries(ohms, bandMode = 4) {
    const mode = bandMode === 5 ? 5 : 4;
    const series = mode === 5 ? "E96" : "E24";
    if (!ohms || ohms <= 0) {
      return { exact: true, series, nearestOhms: 0 };
    }
    const baseList = mode === 5 ? E96_BASE : E24_BASE;
    const exp = Math.floor(Math.log10(ohms));
    let bestVal = ohms;
    let minRelErr = Infinity;

    for (let d = exp - 1; d <= exp + 1; d++) {
      const scale = Math.pow(10, d);
      for (const b of baseList) {
        const cand = +(b * scale).toPrecision(6);
        const err = Math.abs(cand - ohms) / ohms;
        if (err < minRelErr) {
          minRelErr = err;
          bestVal = cand;
        }
      }
    }
    return {
      exact: minRelErr < 0.004,
      series,
      nearestOhms: bestVal,
    };
  }

  function encodeOhmsToBands(targetOhms, bandMode = 4, prevBands = null) {
    const mode = bandMode === 5 ? 5 : 4;
    if (!targetOhms || targetOhms <= 0) {
      return sanitizeBands(prevBands, mode);
    }
    const sigDigits = mode === 5 ? 3 : 2;
    const minBase = sigDigits === 3 ? 100 : 10;
    const maxBase = sigDigits === 3 ? 999 : 99;

    let bestBands = null;
    let bestErr = Infinity;

    for (const multColor of IEC_COLORS) {
      if (multColor.mult === null) continue;
      const rawBase = Math.round(targetOhms / multColor.mult);
      if (rawBase < minBase || rawBase > maxBase) continue;
      const reconstructed = rawBase * multColor.mult;
      const err = Math.abs(reconstructed - targetOhms);
      if (err < bestErr) {
        bestErr = err;
        const digits = String(rawBase)
          .split("")
          .map((d) => IEC_COLORS.find((c) => c.digit === Number(d))?.key || "black");
        bestBands = [...digits, multColor.key];
      }
    }

    if (!bestBands) {
      return sanitizeBands(prevBands, mode);
    }

    if (mode === 5) {
      const tol = prevBands && COLOR_BY_KEY[prevBands[4]]?.tol ? prevBands[4] : "brown";
      return [bestBands[0], bestBands[1], bestBands[2], bestBands[3], tol];
    }
    const tol = prevBands && COLOR_BY_KEY[prevBands[3]]?.tol ? prevBands[3] : "gold";
    return [bestBands[0], bestBands[1], bestBands[2], tol, "brown"];
  }

  function flipBands(bands, bandMode = 4) {
    const mode = bandMode === 5 ? 5 : 4;
    const raw = Array.isArray(bands) ? bands.slice() : [];

    if (mode === 5) {
      const [r0, r1, r2, r3, r4] = raw;
      if (COLOR_BY_KEY[r4]?.digit !== null && r4 !== "black" && COLOR_BY_KEY[r0]?.tol !== null) {
        return sanitizeBands([r4, r3, r2, r1, r0], 5);
      }
      const clean = sanitizeBands(raw, 5);
      const [b0, b1, b2, b3, b4] = clean;
      if (COLOR_BY_KEY[b3]?.digit !== null && b3 !== "black") {
        return sanitizeBands([b3, b2, b1, b0, b4], 5);
      }
      return sanitizeBands([b4, b3, b2, b1, b0], 5);
    }

    const [r0, r1, r2, r3, r4] = raw;
    if (COLOR_BY_KEY[r3]?.digit !== null && r3 !== "black" && COLOR_BY_KEY[r0]?.tol !== null) {
      return sanitizeBands([r3, r2, r1, r0, r4], 4);
    }
    const clean = sanitizeBands(raw, 4);
    const [b0, b1, b2, b3, b4] = clean;
    if (COLOR_BY_KEY[b2]?.digit !== null && b2 !== "black") {
      return sanitizeBands([b2, b1, b0, b3, b4], 4);
    }
    return sanitizeBands([b3, b2, b1, b0, b4], 4);
  }

  function resolveLocale(explicitLocale) {
    if (explicitLocale === "de" || explicitLocale === "en") return explicitLocale;
    if (root && root.document && root.document.documentElement) {
      const lang = (root.document.documentElement.getAttribute("lang") || "").toLowerCase();
      if (lang.startsWith("de")) return "de";
    }
    return "en";
  }

  function calculateFromBands(bands, bandMode = 4, bodyType = null, explicitLocale = null) {
    const mode = bandMode === 5 ? 5 : 4;
    const resolvedBody = bodyType === "metal" || bodyType === "carbon"
      ? bodyType
      : (mode === 5 ? "metal" : "carbon");
    const clean = sanitizeBands(bands, mode, resolvedBody);
    const locale = resolveLocale(explicitLocale);

    let ohms = 0;
    let tolerance = mode === 5 ? "±1%" : "±5%";

    if (mode === 5) {
      const c0 = COLOR_BY_KEY[clean[0]] || COLOR_BY_KEY.yellow;
      const c1 = COLOR_BY_KEY[clean[1]] || COLOR_BY_KEY.violet;
      const c2 = COLOR_BY_KEY[clean[2]] || COLOR_BY_KEY.black;
      const c3 = COLOR_BY_KEY[clean[3]] || COLOR_BY_KEY.orange;
      const c4 = COLOR_BY_KEY[clean[4]] || COLOR_BY_KEY.brown;
      ohms = ((c0.digit ?? 0) * 100 + (c1.digit ?? 0) * 10 + (c2.digit ?? 0)) * (c3.mult ?? 1);
      tolerance = c4.tol || "±1%";
    } else {
      const c0 = COLOR_BY_KEY[clean[0]] || COLOR_BY_KEY.yellow;
      const c1 = COLOR_BY_KEY[clean[1]] || COLOR_BY_KEY.violet;
      const c2 = COLOR_BY_KEY[clean[2]] || COLOR_BY_KEY.red;
      const c3 = COLOR_BY_KEY[clean[3]] || COLOR_BY_KEY.gold;
      ohms = ((c0.digit ?? 0) * 10 + (c1.digit ?? 0)) * (c2.mult ?? 1);
      tolerance = c3.tol || "±5%";
    }

    const formattedOhms = formatOhms(ohms);
    const formattedAsciiOhms = formatAsciiOhms(ohms);
    const formattedValue = `${formattedOhms} ${tolerance}`;
    const eSeries = findNearestESeries(ohms, mode);

    const activeKeys = clean.slice(0, mode);
    const bandLabels = activeKeys.map((k) => {
      const col = COLOR_BY_KEY[k];
      if (!col) return k;
      return locale === "de" ? col.labelDe : col.labelEn;
    });

    const componentName = locale === "de"
      ? `${formattedAsciiOhms} Widerstand`
      : `${formattedAsciiOhms} Resistor`;

    const filmLabel = locale === "de"
      ? (resolvedBody === "metal" ? "Metallschicht" : "Kohleschicht")
      : (resolvedBody === "metal" ? "Metal Film" : "Carbon Film");

    const description = locale === "de"
      ? `Bedrahteter ${filmLabel}-Widerstand, ${formattedValue} (${mode}-Ring: ${bandLabels.join("–")}, Axial)`
      : `Through-Hole ${filmLabel} Resistor, ${formattedValue} (${mode}-Band: ${bandLabels.join("–")}, Axial)`;

    return {
      bandMode: mode,
      bodyType: resolvedBody,
      bands: clean,
      ohms,
      tolerance,
      formattedOhms,
      formattedAsciiOhms,
      formattedValue,
      componentName,
      description,
      eSeries,
      bandLabels,
    };
  }

  /**
   * Core Stage-3 pixel profile band scanner operating directly on an RGBA pixel buffer
   * of size targetW x targetH (already horizontally oriented).
   */
  function analyzeHorizontalStripImageData(rgbaData, targetW, targetH, centerPct = 0.5) {
    const yMin = Math.max(4, Math.round(targetH * (centerPct - 0.16)));
    const yMax = Math.min(targetH - 4, Math.round(targetH * (centerPct + 0.16)));

    const profile = new Array(targetW);
    const hsvProfile = new Array(targetW);

    for (let x = 0; x < targetW; x++) {
      const rList = [];
      const gList = [];
      const bList = [];
      for (let y = yMin; y < yMax; y++) {
        const idx = (y * targetW + x) * 4;
        rList.push(rgbaData[idx]);
        gList.push(rgbaData[idx + 1]);
        bList.push(rgbaData[idx + 2]);
      }
      rList.sort((a, b) => a - b);
      gList.sort((a, b) => a - b);
      bList.sort((a, b) => a - b);
      const m = Math.floor(rList.length / 2);
      const rgb = [rList[m] || 0, gList[m] || 0, bList[m] || 0];
      profile[x] = rgb;
      hsvProfile[x] = rgbToHsv(rgb[0], rgb[1], rgb[2]);
    }

    const xStart = Math.round(targetW * 0.08);
    const xEnd = Math.round(targetW * 0.92);
    const bgR = [];
    const bgG = [];
    const bgB = [];
    for (let x = xStart; x <= xEnd; x++) {
      bgR.push(profile[x][0]);
      bgG.push(profile[x][1]);
      bgB.push(profile[x][2]);
    }
    bgR.sort((a, b) => a - b);
    bgG.sort((a, b) => a - b);
    bgB.sort((a, b) => a - b);
    const mid = Math.floor(bgR.length / 2);
    const bodyRgb = [bgR[mid] || 215, bgG[mid] || 185, bgB[mid] || 145];
    const [bgH, bgS] = rgbToHsv(bodyRgb[0], bodyRgb[1], bodyRgb[2]);

    const isBandCol = new Uint8Array(targetW);
    for (let x = xStart; x <= xEnd; x++) {
      const [r, g, b] = profile[x];
      const [ph, ps, pv] = hsvProfile[x];
      const dr = r - bodyRgb[0];
      const dg = g - bodyRgb[1];
      const db = b - bodyRgb[2];
      const rgbDist = Math.sqrt(dr * dr + dg * dg + db * db);
      const hueDiff = Math.min(Math.abs(ph - bgH), 360 - Math.abs(ph - bgH));

      const isSaturatedRing = ps > bgS + 0.16;
      const isDistinctHueRing = (hueDiff > 18 && ps > 0.34) || (hueDiff > 26 && ps > 0.22 && rgbDist > 42);
      const isDarkRing = pv < 0.28;
      const isBrightYellowOrWhite = pv > 0.78 && (ps > 0.55 || ps < 0.15) && rgbDist > 34;
      const isNeutralRingOnBlueBody = bgS > 0.32 && ps < bgS - 0.20 && rgbDist > 36;

      if (
        rgbDist > 32 &&
        (isSaturatedRing || isDistinctHueRing || isDarkRing || isBrightYellowOrWhite || isNeutralRingOnBlueBody)
      ) {
        isBandCol[x] = 1;
      }
    }

    // Close 1px specular highlight gaps inside a ring
    for (let x = xStart + 1; x < xEnd - 1; x++) {
      if (!isBandCol[x] && isBandCol[x - 1] && isBandCol[x + 1]) {
        isBandCol[x] = 1;
      }
    }

    const rawSegments = [];
    let inSeg = false;
    let segStart = 0;
    for (let x = xStart; x <= xEnd; x++) {
      if (isBandCol[x] && !inSeg) {
        inSeg = true;
        segStart = x;
      } else if ((!isBandCol[x] || x === xEnd) && inSeg) {
        inSeg = false;
        const segEnd = isBandCol[x] && x === xEnd ? x : x - 1;
        const w = segEnd - segStart + 1;
        if (w >= 4 && w <= targetW * 0.18) {
          rawSegments.push({ x1: segStart, x2: segEnd });
        }
      }
    }

    const merged = [];
    for (const seg of rawSegments) {
      if (merged.length > 0 && seg.x1 - merged[merged.length - 1].x2 <= 5) {
        merged[merged.length - 1].x2 = seg.x2;
      } else {
        merged.push({ ...seg });
      }
    }

    const segments = merged.map((seg) => {
      const w = seg.x2 - seg.x1 + 1;
      const c1 = seg.x1 + Math.floor(w * 0.2);
      const c2 = Math.max(c1, seg.x2 - Math.floor(w * 0.2));
      let sr = 0;
      let sg = 0;
      let sb = 0;
      let n = 0;
      for (let k = c1; k <= c2; k++) {
        sr += profile[k][0];
        sg += profile[k][1];
        sb += profile[k][2];
        n++;
      }
      const avgRgb = [sr / Math.max(1, n), sg / Math.max(1, n), sb / Math.max(1, n)];
      return {
        x1: seg.x1,
        x2: seg.x2,
        centerX: Math.round((seg.x1 + seg.x2) / 2),
        rgb: avgRgb,
        previewColor: classifyHsvBand(avgRgb, false),
      };
    });

    const isBlueBody =
      (bodyRgb[2] > bodyRgb[0] * 0.82 && bodyRgb[1] > 110 && bodyRgb[2] > bodyRgb[0] + 6) ||
      (bodyRgb[2] > 120 && bodyRgb[0] < 160);

    if (segments.length < 3) {
      return {
        detected: false,
        segmentCount: segments.length,
        segments,
        bodyRgb,
        isBlueBody,
        xStart,
        xEnd,
        yMin,
        yMax,
      };
    }

    const use5Bands = segments.length >= 5 || (isBlueBody && segments.length >= 4);
    let bandMode = use5Bands ? 5 : 4;
    let bodyType = use5Bands ? "metal" : isBlueBody ? "metal" : "carbon";
    let bands = ["yellow", "violet", "red", "gold", "brown"];

    if (use5Bands) {
      let picked = segments.slice(0, 5);
      if (picked.length === 5) {
        const gapLeft = picked[1].centerX - picked[0].centerX;
        const gapRight = picked[4].centerX - picked[3].centerX;
        if (gapLeft > gapRight * 1.3) {
          picked = picked.slice().reverse();
        }
      }
      const c1 = classifyHsvBand(picked[0].rgb, false);
      const c2 = classifyHsvBand(picked[1].rgb, false);
      const c3 = classifyHsvBand(picked[2].rgb, false);
      const c4 = picked[3] ? classifyHsvBand(picked[3].rgb, false) : COLOR_BY_KEY.brown;
      const c5 = picked[4]
        ? classifyHsvBand(picked[4].rgb, true)
        : isBlueBody
          ? COLOR_BY_KEY.brown
          : COLOR_BY_KEY.gold;

      bands = [
        c1.digit !== null && c1.key !== "black" ? c1.key : "brown",
        c2.digit !== null ? c2.key : "black",
        c3.digit !== null ? c3.key : "black",
        c4.mult !== null ? c4.key : "brown",
        c5.tol !== null ? c5.key : "brown",
      ];
    } else {
      let picked = segments.slice(0, 4);
      if (picked.length === 4) {
        const gapLeft = picked[1].centerX - picked[0].centerX;
        const gapRight = picked[3].centerX - picked[2].centerX;
        if (gapLeft > gapRight * 1.35) {
          picked = picked.slice().reverse();
        }
      } else if (picked.length === 3) {
        const distLeft = picked[0].centerX - xStart;
        const distRight = xEnd - picked[2].centerX;
        if (distLeft > distRight * 1.4) {
          picked = picked.slice().reverse();
        }
      }

      const c1 = classifyHsvBand(picked[0].rgb, false);
      const c2 = classifyHsvBand(picked[1].rgb, false);
      const c3 = classifyHsvBand(picked[2].rgb, false);
      const c4 = picked[3] ? classifyHsvBand(picked[3].rgb, true) : COLOR_BY_KEY.gold;

      bands = [
        c1.digit !== null && c1.key !== "black" ? c1.key : "red",
        c2.digit !== null ? c2.key : "red",
        c3.mult !== null ? c3.key : "brown",
        c4.tol !== null ? c4.key : "gold",
        "brown",
      ];
    }

    const calc = calculateFromBands(bands, bandMode, bodyType);
    return {
      detected: true,
      segmentCount: segments.length,
      segments,
      bodyRgb,
      isBlueBody,
      xStart,
      xEnd,
      yMin,
      yMax,
      ...calc,
    };
  }

  /**
   * Stage-0 connected-components detector on RGBA pixel data (scaled down to <=320px).
   * Locates individual beige (4-band carbon) and blue (5-band metal) resistor bodies,
   * whether horizontal or vertical, loose or parallel in a tape strip.
   */
  function locateResistorBodiesInRgba(rgbaData, w, h, srcW, srcH) {
    const scaleX = w / Math.max(1, srcW);
    const scaleY = h / Math.max(1, srcH);

    const mask = new Uint8Array(w * h);
    const lumArr = new Float32Array(w * h);
    const satArr = new Float32Array(w * h);
    const hueArr = new Float32Array(w * h);
    const valArr = new Float32Array(w * h);
    let neutralBgCount = 0;

    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const p = y * w + x;
        const idx = p * 4;
        const r = rgbaData[idx];
        const g = rgbaData[idx + 1];
        const b = rgbaData[idx + 2];
        const [hv, s, v] = rgbToHsv(r, g, b);
        const lum = 0.299 * r + 0.587 * g + 0.114 * b;
        lumArr[p] = lum;
        satArr[p] = s;
        hueArr[p] = hv;
        valArr[p] = v;
        if (lum > 135 && s < 0.26) neutralBgCount++;
        const isWarmBeigeBody = r > b + 15 && s > 0.18;
        const isBlueMetalBody = b > r + 15 && s > 0.22;
        if (v > 0.22 && (isWarmBeigeBody || isBlueMetalBody || s > 0.35)) {
          mask[p] = 1;
        }
      }
    }

    if (neutralBgCount / Math.max(1, w * h) < 0.22) {
      return [];
    }

    const visited = new Uint8Array(w * h);
    const clusters = [];
    const q = new Int32Array(w * h);

    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const startIdx = y * w + x;
        if (!mask[startIdx] || visited[startIdx]) continue;

        let head = 0;
        let tail = 0;
        q[tail++] = startIdx;
        visited[startIdx] = 1;

        let minX = x;
        let maxX = x;
        let minY = y;
        let maxY = y;
        let area = 0;

        while (head < tail) {
          const curr = q[head++];
          const cy = Math.floor(curr / w);
          const cx = curr % w;
          area++;
          if (cx < minX) minX = cx;
          if (cx > maxX) maxX = cx;
          if (cy < minY) minY = cy;
          if (cy > maxY) maxY = cy;

          if (cy > 0 && mask[curr - w] && !visited[curr - w]) {
            visited[curr - w] = 1;
            q[tail++] = curr - w;
          }
          if (cy < h - 1 && mask[curr + w] && !visited[curr + w]) {
            visited[curr + w] = 1;
            q[tail++] = curr + w;
          }
          if (cx > 0 && mask[curr - 1] && !visited[curr - 1]) {
            visited[curr - 1] = 1;
            q[tail++] = curr - 1;
          }
          if (cx < w - 1 && mask[curr + 1] && !visited[curr + 1]) {
            visited[curr + 1] = 1;
            q[tail++] = curr + 1;
          }
        }

        const bw = maxX - minX + 1;
        const bh = maxY - minY + 1;
        const aspect = Math.max(bw, bh) / Math.max(1, Math.min(bw, bh));
        const areaFrac = area / (w * h);
        const touchesBorder = minX <= 1 || maxX >= w - 2 || minY <= 1 || maxY >= h - 2;

        if (!touchesBorder && area >= 90 && areaFrac <= 0.32 && aspect >= 1.42 && aspect <= 9.2) {
          const isVert = bh > bw * 1.15;
          const pad = Math.max(3, Math.round(Math.min(bw, bh) * 0.35));
          let flankTotal = 0;
          let flankNeutral = 0;
          if (isVert) {
            const y0 = minY + Math.floor(bh * 0.2);
            const y1 = maxY - Math.floor(bh * 0.2);
            for (let yy = y0; yy <= y1; yy++) {
              for (let xx = Math.max(0, minX - pad); xx < minX; xx++) {
                const p = yy * w + xx;
                flankTotal++;
                if (lumArr[p] > 130 && satArr[p] < 0.28) flankNeutral++;
              }
              for (let xx = maxX + 1; xx <= Math.min(w - 1, maxX + pad); xx++) {
                const p = yy * w + xx;
                flankTotal++;
                if (lumArr[p] > 130 && satArr[p] < 0.28) flankNeutral++;
              }
            }
          } else {
            const x0 = minX + Math.floor(bw * 0.2);
            const x1 = maxX - Math.floor(bw * 0.2);
            for (let xx = x0; xx <= x1; xx++) {
              for (let yy = Math.max(0, minY - pad); yy < minY; yy++) {
                const p = yy * w + xx;
                flankTotal++;
                if (lumArr[p] > 130 && satArr[p] < 0.28) flankNeutral++;
              }
              for (let yy = maxY + 1; yy <= Math.min(h - 1, maxY + pad); yy++) {
                const p = yy * w + xx;
                flankTotal++;
                if (lumArr[p] > 130 && satArr[p] < 0.28) flankNeutral++;
              }
            }
          }
          if (flankTotal > 0 && flankNeutral / flankTotal < 0.36) continue;

          let boxTotal = 0;
          let bandLikePixels = 0;
          for (let yy = minY; yy <= maxY; yy++) {
            for (let xx = minX; xx <= maxX; xx++) {
              const p = yy * w + xx;
              boxTotal++;
              const hv = hueArr[p];
              const sv = satArr[p];
              const vv = valArr[p];
              if ((sv > 0.42 && (hv < 14 || hv > 38)) || vv < 0.26) {
                bandLikePixels++;
              }
            }
          }
          if (boxTotal > 0 && bandLikePixels / boxTotal < 0.035) continue;

          const cx = (minX + maxX) / 2;
          const cy = (minY + maxY) / 2;
          const distCenter = Math.hypot(cx / w - 0.5, cy / h - 0.5);
          const score = area * (1.2 - distCenter);

          clusters.push({
            x1: Math.max(0, Math.round(minX / scaleX)),
            y1: Math.max(0, Math.round(minY / scaleY)),
            x2: Math.min(srcW, Math.round((maxX + 1) / scaleX)),
            y2: Math.min(srcH, Math.round((maxY + 1) / scaleY)),
            vertical: isVert,
            score,
          });
        }
      }
    }

    clusters.sort((a, b) => {
      const rowA = Math.round(a.y1 / Math.max(1, srcH * 0.2));
      const rowB = Math.round(b.y1 / Math.max(1, srcH * 0.2));
      if (rowA !== rowB) return rowA - rowB;
      return a.x1 - b.x1;
    });

    return clusters;
  }

  function createOffscreenCanvas(w, h) {
    if (!root || !root.document) return null;
    const c = root.document.createElement("canvas");
    c.width = w;
    c.height = h;
    return c;
  }

  function locateAllResistorBodies(sourceEl, srcW, srcH) {
    const w0 = srcW || sourceEl.naturalWidth || sourceEl.videoWidth || sourceEl.width || 0;
    const h0 = srcH || sourceEl.naturalHeight || sourceEl.videoHeight || sourceEl.height || 0;
    if (!w0 || !h0) return [];

    const workMax = 320;
    const scale = Math.min(1, workMax / Math.max(w0, h0));
    const w = Math.max(16, Math.round(w0 * scale));
    const h = Math.max(16, Math.round(h0 * scale));

    const tmpCanvas = createOffscreenCanvas(w, h);
    if (!tmpCanvas) return [];
    const ctx = tmpCanvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return [];
    ctx.drawImage(sourceEl, 0, 0, w, h);
    const rgba = ctx.getImageData(0, 0, w, h).data;
    return locateResistorBodiesInRgba(rgba, w, h, w0, h0);
  }

  /**
   * Scans a specific normalized or pixel bounding box crop of `sourceEl`.
   * If the crop contains a full resistor + leads (e.g. an LLM bounding box),
   * refines onto the inner resistor body if possible so end-caps/leads do not skew scan bounds.
   */
  function scanResistorBoxCrop(sourceEl, normBox, options = {}) {
    const srcW = sourceEl && (sourceEl.naturalWidth || sourceEl.videoWidth || sourceEl.width || 0);
    const srcH = sourceEl && (sourceEl.naturalHeight || sourceEl.videoHeight || sourceEl.height || 0);
    if (!srcW || !srcH) {
      return { detected: false, segmentCount: 0, segments: [] };
    }

    const bx = Math.max(0, Math.min(0.98, Number(normBox && normBox.x) || 0));
    const by = Math.max(0, Math.min(0.98, Number(normBox && normBox.y) || 0));
    const bw = Math.max(0.02, Math.min(1 - bx, Number(normBox && normBox.w) || 1));
    const bh = Math.max(0.02, Math.min(1 - by, Number(normBox && normBox.h) || 1));

    let px1 = Math.round(bx * srcW);
    let py1 = Math.round(by * srcH);
    let px2 = Math.round((bx + bw) * srcW);
    let py2 = Math.round((by + bh) * srcH);

    // If the box covers a broad region (e.g. LLM box including long wire leads),
    // try locating the tight resistor body inside the crop first.
    const cropW = Math.max(16, px2 - px1);
    const cropH = Math.max(16, py2 - py1);
    let vertical = options.vertical !== undefined ? Boolean(options.vertical) : cropH > cropW * 1.15;

    if (options.refineBody !== false && cropW >= 28 && cropH >= 28) {
      const subCanvas = createOffscreenCanvas(cropW, cropH);
      if (subCanvas) {
        const subCtx = subCanvas.getContext("2d", { willReadFrequently: true });
        if (subCtx) {
          subCtx.drawImage(sourceEl, px1, py1, cropW, cropH, 0, 0, cropW, cropH);
          const innerClusters = locateAllResistorBodies(subCanvas, cropW, cropH);
          if (innerClusters.length > 0) {
            innerClusters.sort((a, b) => (b.score || 0) - (a.score || 0));
            const best = innerClusters[0];
            px1 += best.x1;
            py1 += best.y1;
            px2 = px1 + Math.max(12, best.x2 - best.x1);
            py2 = py1 + Math.max(12, best.y2 - best.y1);
            vertical = Boolean(best.vertical);
          }
        }
      }
    }

    const finalW = Math.max(12, px2 - px1);
    const finalH = Math.max(12, py2 - py1);
    const targetW = 360;
    const targetH = 90;

    const scanCanvas = options.previewCanvas || createOffscreenCanvas(targetW, targetH);
    if (!scanCanvas) {
      return { detected: false, segmentCount: 0, segments: [] };
    }
    scanCanvas.width = targetW;
    scanCanvas.height = targetH;
    const sctx = scanCanvas.getContext("2d", { willReadFrequently: true });
    if (!sctx) {
      return { detected: false, segmentCount: 0, segments: [] };
    }

    sctx.save();
    if (vertical) {
      sctx.translate(targetW / 2, targetH / 2);
      sctx.rotate(-Math.PI / 2);
      sctx.drawImage(sourceEl, px1, py1, finalW, finalH, -targetH / 2, -targetW / 2, targetH, targetW);
    } else {
      sctx.drawImage(sourceEl, px1, py1, finalW, finalH, 0, 0, targetW, targetH);
    }
    sctx.restore();

    const rgba = sctx.getImageData(0, 0, targetW, targetH).data;
    const centerPct = typeof options.centerPct === "number" ? options.centerPct : 0.5;
    const res = analyzeHorizontalStripImageData(rgba, targetW, targetH, centerPct);

    if (options.previewCanvas) {
      sctx.strokeStyle = "rgba(56, 189, 248, 0.8)";
      sctx.lineWidth = 1.5;
      sctx.strokeRect(res.xStart, res.yMin, res.xEnd - res.xStart, res.yMax - res.yMin);
      for (const seg of res.segments || []) {
        sctx.strokeStyle = "#10b981";
        sctx.lineWidth = 2;
        sctx.strokeRect(seg.x1, res.yMin - 2, seg.x2 - seg.x1, res.yMax - res.yMin + 4);
        sctx.fillStyle = seg.previewColor ? seg.previewColor.hex : "#f59e0b";
        sctx.fillRect(seg.x1, 2, Math.max(6, seg.x2 - seg.x1), 7);
      }
    }

    return {
      ...res,
      vertical,
      LocaleResult: res.detected
        ? calculateFromBands(res.bands, res.bandMode, res.bodyType, options.locale)
        : null,
    };
  }

  /**
   * Stage 0 + Stage 3 Pre-Scan on full uploaded/captured image.
   * Returns individual normalized bounding boxes + decoded resistor values for every
   * axial resistor detected in the image (horizontal or vertical, single or taped row).
   */
  function preScanImageElement(sourceEl, explicitLocale = null) {
    const srcW = sourceEl && (sourceEl.naturalWidth || sourceEl.videoWidth || sourceEl.width || 0);
    const srcH = sourceEl && (sourceEl.naturalHeight || sourceEl.videoHeight || sourceEl.height || 0);
    if (!srcW || !srcH) return [];

    const clusters = locateAllResistorBodies(sourceEl, srcW, srcH);
    if (!clusters.length) return [];

    const locale = resolveLocale(explicitLocale);
    const out = [];

    for (const cluster of clusters) {
      const bw = Math.max(8, cluster.x2 - cluster.x1);
      const bh = Math.max(8, cluster.y2 - cluster.y1);
      const bodyNorm = {
        x: cluster.x1 / srcW,
        y: cluster.y1 / srcH,
        w: bw / srcW,
        h: bh / srcH,
      };

      const scan = scanResistorBoxCrop(sourceEl, bodyNorm, {
        vertical: cluster.vertical,
        refineBody: false,
        locale,
      });

      if (!scan.detected) continue;

      const localized = calculateFromBands(scan.bands, scan.bandMode, scan.bodyType, locale);

      // Slight axial lead padding along longitudinal axis so the UI box frames the resistor cleanly
      const padAlongX = cluster.vertical ? bw * 0.08 : bw * 0.14;
      const padAlongY = cluster.vertical ? bh * 0.14 : bh * 0.08;
      const xmin = Math.max(0, Math.min(1, (cluster.x1 - padAlongX) / srcW));
      const ymin = Math.max(0, Math.min(1, (cluster.y1 - padAlongY) / srcH));
      const xmax = Math.max(xmin + 0.015, Math.min(1, (cluster.x2 + padAlongX) / srcW));
      const ymax = Math.max(ymin + 0.015, Math.min(1, (cluster.y2 + padAlongY) / srcH));

      const round4 = (v) => Math.round(v * 10000) / 10000;
      out.push({
        xmin: round4(xmin),
        ymin: round4(ymin),
        xmax: round4(xmax),
        ymax: round4(ymax),
        vertical: Boolean(cluster.vertical),
        bandMode: localized.bandMode,
        bodyType: localized.bodyType,
        bands: localized.bands.slice(0, localized.bandMode),
        ohms: localized.ohms,
        tolerance: localized.tolerance,
        value: localized.formattedValue,
        name: localized.componentName,
        description: localized.description,
        categoryPath: ["Electronics", "Resistors"],
        package: "Axial",
        footprint: DEFAULT_AXIAL_FOOTPRINT,
        componentClass: "resistor",
      });
    }

    return out;
  }

  return {
    IEC_COLORS,
    COLOR_BY_KEY,
    DEFAULT_AXIAL_FOOTPRINT,
    rgbToHsv,
    classifyHsvBand,
    formatOhms,
    formatAsciiOhms,
    formatMultiplier,
    parseResistanceString,
    getSlotType,
    isColorValidForSlot,
    sanitizeBands,
    findNearestESeries,
    encodeOhmsToBands,
    flipBands,
    calculateFromBands,
    analyzeHorizontalStripImageData,
    locateResistorBodiesInRgba,
    locateAllResistorBodies,
    scanResistorBoxCrop,
    preScanImageElement,
  };
});
