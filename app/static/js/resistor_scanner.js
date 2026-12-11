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
  if (typeof window !== "undefined") {
    window.BeakerResistorScanner = exported;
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

  function rgbToLab(r, g, b) {
    let rn = Math.max(0, Math.min(255, r)) / 255;
    let gn = Math.max(0, Math.min(255, g)) / 255;
    let bn = Math.max(0, Math.min(255, b)) / 255;
    rn = rn > 0.04045 ? Math.pow((rn + 0.055) / 1.055, 2.4) : rn / 12.92;
    gn = gn > 0.04045 ? Math.pow((gn + 0.055) / 1.055, 2.4) : gn / 12.92;
    bn = bn > 0.04045 ? Math.pow((bn + 0.055) / 1.055, 2.4) : bn / 12.92;
    const x = (rn * 0.4124564 + gn * 0.3575761 + bn * 0.1804375) / 0.95047;
    const y = rn * 0.2126729 + gn * 0.7151522 + bn * 0.0721750;
    const z = (rn * 0.0193339 + gn * 0.1191920 + bn * 0.9503041) / 1.08883;
    const f = (t) => (t > 0.008856 ? Math.cbrt(t) : 7.787 * t + 16 / 116);
    const fx = f(x);
    const fy = f(y);
    const fz = f(z);
    return [116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)];
  }

  const IEC_COLORS_WITH_LAB = IEC_COLORS.map((c) => ({
    ...c,
    lab: rgbToLab(c.rgb[0], c.rgb[1], c.rgb[2]),
  }));

  const E24_MANTISSAS = new Set(E24_BASE.map((v) => Math.round(v * 10)));

  /**
   * Specular highlight detector: V > 0.88 && S < 0.22
   */
  function isSpecularHighlight(r, g, b) {
    const [, s, v] = rgbToHsv(r, g, b);
    return v > 0.88 && s < 0.22;
  }

  /**
   * Contrast normalization / background subtraction relative to local resistor body color.
   * Compensates both illuminant cast and semi-translucent body bleed-through in RGB & CIE Lab
   * so Violet on warm beige carbon bodies does not drift into Reddish-Orange/Brown.
   */
  function normalizeRingAgainstBody(rgb, bodyRgb) {
    const clampedRgb = [
      Math.max(0, Math.min(255, Number(rgb[0]) || 0)),
      Math.max(0, Math.min(255, Number(rgb[1]) || 0)),
      Math.max(0, Math.min(255, Number(rgb[2]) || 0)),
    ];
    if (!Array.isArray(bodyRgb) || bodyRgb.length < 3) {
      return { rgb: clampedRgb, lab: rgbToLab(clampedRgb[0], clampedRgb[1], clampedRgb[2]) };
    }
    const [, s, v] = rgbToHsv(clampedRgb[0], clampedRgb[1], clampedRgb[2]);
    if (v < 0.20 || (v > 0.86 && s < 0.14)) {
      return { rgb: clampedRgb, lab: rgbToLab(clampedRgb[0], clampedRgb[1], clampedRgb[2]) };
    }

    const isBlueBody =
      (bodyRgb[2] > bodyRgb[0] * 0.82 && bodyRgb[1] > 110 && bodyRgb[2] > bodyRgb[0] + 6) ||
      (bodyRgb[2] > 120 && bodyRgb[0] < 160);
    const canonBody = isBlueBody ? [72, 158, 215] : [208, 182, 148];

    const clampGain = (g) => Math.max(0.72, Math.min(1.38, g));
    const gR = clampGain(canonBody[0] / Math.max(30, bodyRgb[0]));
    const gG = clampGain(canonBody[1] / Math.max(30, bodyRgb[1]));
    const gB = clampGain(canonBody[2] / Math.max(30, bodyRgb[2]));

    let wbR = Math.min(255, clampedRgb[0] * gR);
    let wbG = Math.min(255, clampedRgb[1] * gG);
    let wbB = Math.min(255, clampedRgb[2] * gB);

    const dr = wbR - canonBody[0];
    const dg = wbG - canonBody[1];
    const db = wbB - canonBody[2];
    const distToBody = Math.sqrt(dr * dr + dg * dg + db * db);

    const [, wba, wbb] = rgbToLab(wbR, wbG, wbB);
    const [, cba, cbb] = rgbToLab(canonBody[0], canonBody[1], canonBody[2]);
    const relDa = wba - cba * 0.45;
    const relDb = wbb - cbb * 0.45;
    const relChroma = Math.hypot(relDa, relDb);

    if (relChroma > 12 && distToBody < 145) {
      const alpha = Math.max(0.12, Math.min(0.36, (1 - distToBody / 170) * 0.42));
      wbR = Math.max(0, Math.min(255, (wbR - alpha * canonBody[0]) / (1 - alpha)));
      wbG = Math.max(0, Math.min(255, (wbG - alpha * canonBody[1]) / (1 - alpha)));
      wbB = Math.max(0, Math.min(255, (wbB - alpha * canonBody[2]) / (1 - alpha)));
    }

    const [L, a, b] = rgbToLab(wbR, wbG, wbB);
    const subScale = relChroma > 10 ? 0.22 : 0.0;
    return {
      rgb: [wbR, wbG, wbB],
      lab: [L, a - cba * subScale, b - cbb * subScale],
    };
  }

  /**
   * Ranks IEC 60062 reference colors for a given slot ("digit" | "digit1" | "mult" | "tol" | "any")
   * using body-subtracted CIE Lab distance.
   */
  function rankBandColors(rgb, bodyRgb = null, slotType = "any") {
    const norm = normalizeRingAgainstBody(rgb, bodyRgb);
    const [L, a, b] = norm.lab;
    const [, s, v] = rgbToHsv(norm.rgb[0], norm.rgb[1], norm.rgb[2]);
    const chroma = Math.hypot(a, b);

    const scored = [];
    for (const c of IEC_COLORS_WITH_LAB) {
      if ((slotType === "digit" || slotType === "digit1") && c.digit === null) continue;
      if (slotType === "digit1" && c.key === "black") continue;
      if (slotType === "mult" && c.mult === null) continue;
      if (slotType === "tol" && c.tol === null) continue;

      let penalty = 0;
      if (slotType === "mult" && (c.key === "gold" || c.key === "silver")) {
        penalty += 10;
      }
      if (slotType === "tol" && (c.key === "gold" || c.key === "silver")) {
        penalty -= 6;
      }
      if ((c.key === "grey" || c.key === "silver" || c.key === "white") && chroma > 18) {
        penalty += (chroma - 18) * 1.1;
      }
      if (c.key === "yellow" && v < 0.72 && s < 0.72) {
        penalty += 12;
      }
      if (c.key === "gold" && v > 0.88 && s > 0.82) {
        penalty += 14;
      }

      const dL = (L - c.lab[0]) * 0.85;
      const da = a - c.lab[1];
      const db = b - c.lab[2];
      const dist = Math.sqrt(dL * dL + da * da + db * db) + penalty;
      scored.push({ color: COLOR_BY_KEY[c.key], key: c.key, dist });
    }
    scored.sort((x, y) => x.dist - y.dist);
    return scored;
  }

  function goldSilverAnchorMargin(rgb, bodyRgb) {
    const allRanked = rankBandColors(rgb, bodyRgb, "any");
    let bestGoldSilver = Infinity;
    let bestValidFirstDigit = Infinity;
    for (const entry of allRanked) {
      if (entry.key === "gold" || entry.key === "silver") {
        if (entry.dist < bestGoldSilver) bestGoldSilver = entry.dist;
      } else if (entry.color.digit !== null && entry.key !== "black") {
        if (entry.dist < bestValidFirstDigit) bestValidFirstDigit = entry.dist;
      }
    }
    // Additional metallic luster cue for gold vs bright yellow
    const [, s, v] = rgbToHsv(rgb[0], rgb[1], rgb[2]);
    let metallicBonus = 0;
    if (s >= 0.25 && s <= 0.83 && v >= 0.42 && v <= 0.84) {
      metallicBonus = 4;
    } else if (s < 0.22 && v >= 0.48 && v <= 0.84) {
      metallicBonus = 4;
    }
    return bestValidFirstDigit - bestGoldSilver + metallicBonus;
  }

  function classifyHsvBand(rgb, isToleranceSlot = false, bodyRgb = null) {
    if (bodyRgb) {
      const ranked = rankBandColors(rgb, bodyRgb, isToleranceSlot ? "tol" : "any");
      if (ranked.length > 0) {
        if (!isToleranceSlot && (ranked[0].key === "gold" || ranked[0].key === "silver")) {
          const [, s, v] = rgbToHsv(rgb[0], rgb[1], rgb[2]);
          if (ranked[0].key === "gold" && (s > 0.80 || v > 0.86)) {
            return COLOR_BY_KEY.yellow;
          }
        }
        return ranked[0].color;
      }
    }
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
      relError: minRelErr,
      series,
      nearestOhms: bestVal,
    };
  }

  function isValidE24Ohms(ohms, tolerancePct = 0.08) {
    if (!ohms || ohms <= 0 || !Number.isFinite(ohms)) return false;
    const info = findNearestESeries(ohms, 4);
    if (!info.nearestOhms || info.nearestOhms <= 0) return false;
    return Math.abs(info.nearestOhms - ohms) / info.nearestOhms <= tolerancePct;
  }

  function isPlausiblePreScanE24(ohms, bandMode = 4, isBlueBody = false) {
    if (!isValidE24Ohms(ohms, 0.08)) return false;
    const e24Info = findNearestESeries(ohms, 4);
    const relErrE24 =
      e24Info.nearestOhms > 0 ? Math.abs(e24Info.nearestOhms - ohms) / e24Info.nearestOhms : Infinity;
    if (bandMode === 5) {
      if (relErrE24 <= 0.015) return true;
      if (isBlueBody) {
        const e96Info = findNearestESeries(ohms, 5);
        return Boolean(e96Info.exact) && relErrE24 <= 0.08;
      }
      return false;
    }
    return relErrE24 <= 0.015;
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
  function analyzeHorizontalStripImageData(rgbaData, targetW, targetH, centerPct = 0.5, options = {}) {
    const forcedBodyType =
      options && (options.forcedBodyType === "carbon" || options.forcedBodyType === "metal")
        ? options.forcedBodyType
        : null;
    const yMin = Math.max(4, Math.round(targetH * (centerPct - 0.16)));
    const yMax = Math.min(targetH - 4, Math.round(targetH * (centerPct + 0.16)));
    const rowCount = Math.max(1, yMax - yMin);

    const profile = new Array(targetW);
    const hsvProfile = new Array(targetW);
    const colIsGlare = new Uint8Array(targetW);

    for (let x = 0; x < targetW; x++) {
      const rClean = [];
      const gClean = [];
      const bClean = [];
      const rAll = [];
      const gAll = [];
      const bAll = [];
      let glarePixels = 0;

      for (let y = yMin; y < yMax; y++) {
        const idx = (y * targetW + x) * 4;
        const r = rgbaData[idx];
        const g = rgbaData[idx + 1];
        const b = rgbaData[idx + 2];
        rAll.push(r);
        gAll.push(g);
        bAll.push(b);
        if (isSpecularHighlight(r, g, b)) {
          glarePixels++;
        } else {
          rClean.push(r);
          gClean.push(g);
          bClean.push(b);
        }
      }

      // Suppress specular highlight pixels (V > 0.88 && S < 0.22) whenever underlying pigment rows exist
      const useClean = rClean.length >= Math.max(2, Math.ceil(rowCount * 0.18));
      const rSrc = useClean ? rClean : rAll;
      const gSrc = useClean ? gClean : gAll;
      const bSrc = useClean ? bClean : bAll;
      if (!useClean && glarePixels > rowCount * 0.7) {
        colIsGlare[x] = 1;
      }

      rSrc.sort((a, b) => a - b);
      gSrc.sort((a, b) => a - b);
      bSrc.sort((a, b) => a - b);
      const m = Math.floor(rSrc.length / 2);
      const rgb = [rSrc[m] || 0, gSrc[m] || 0, bSrc[m] || 0];
      profile[x] = rgb;
      hsvProfile[x] = rgbToHsv(rgb[0], rgb[1], rgb[2]);
      if (isSpecularHighlight(rgb[0], rgb[1], rgb[2])) {
        colIsGlare[x] = 1;
      }
    }

    // Estimate resistor body color from central 50% core first (avoids padded wire leads/bench at crop ends)
    const coreStart = Math.round(targetW * 0.24);
    const coreEnd = Math.round(targetW * 0.76);
    const bgR = [];
    const bgG = [];
    const bgB = [];
    for (let x = coreStart; x <= coreEnd; x++) {
      if (colIsGlare[x]) continue;
      bgR.push(profile[x][0]);
      bgG.push(profile[x][1]);
      bgB.push(profile[x][2]);
    }
    if (!bgR.length) {
      for (let x = coreStart; x <= coreEnd; x++) {
        bgR.push(profile[x][0]);
        bgG.push(profile[x][1]);
        bgB.push(profile[x][2]);
      }
    }
    bgR.sort((a, b) => a - b);
    bgG.sort((a, b) => a - b);
    bgB.sort((a, b) => a - b);
    const mid = Math.floor(bgR.length / 2);
    let bodyRgb = [bgR[mid] || 215, bgG[mid] || 185, bgB[mid] || 145];
    const [bgH, bgS] = rgbToHsv(bodyRgb[0], bodyRgb[1], bodyRgb[2]);

    // Trim outer neutral wire-lead / bench-background margins when scanning a padded bounding box
    const isBodyColumn = (x) => {
      const [r, g, b] = profile[x];
      const [, s, v] = hsvProfile[x];
      if (v < 0.16) return false;
      const warmBeige = r > b + 14 && s > 0.17;
      const coolBlue = b > r + 14 && s > 0.20;
      const drB = r - bodyRgb[0];
      const dgB = g - bodyRgb[1];
      const dbB = b - bodyRgb[2];
      const nearCoreBody = bgS > 0.16 && Math.sqrt(drB * drB + dgB * dgB + dbB * dbB) <= 38;
      return warmBeige || coolBlue || nearCoreBody;
    };

    let bodyLeft = -1;
    let bodyRight = -1;
    for (let x = 0; x < targetW; x++) {
      if (isBodyColumn(x)) {
        bodyLeft = x;
        break;
      }
    }
    for (let x = targetW - 1; x >= 0; x--) {
      if (isBodyColumn(x)) {
        bodyRight = x;
        break;
      }
    }

    let xStart = Math.round(targetW * 0.08);
    let xEnd = Math.round(targetW * 0.92);
    if (bodyLeft >= 0 && bodyRight - bodyLeft >= targetW * 0.38) {
      const bodySpan = bodyRight - bodyLeft + 1;
      const bodyInset = Math.max(6, Math.round(bodySpan * 0.06));
      xStart = Math.max(xStart, bodyLeft + bodyInset);
      xEnd = Math.min(xEnd, bodyRight - bodyInset);
    }
    const bodyLabInit = rgbToLab(bodyRgb[0], bodyRgb[1], bodyRgb[2]);

    const isBandCol = new Uint8Array(targetW);
    for (let x = xStart; x <= xEnd; x++) {
      if (colIsGlare[x]) {
        // Only treat a full-height bright neutral column as a candidate White band if it stands out strongly from body
        const drG = profile[x][0] - bodyRgb[0];
        const dgG = profile[x][1] - bodyRgb[1];
        const dbG = profile[x][2] - bodyRgb[2];
        const distG = Math.sqrt(drG * drG + dgG * dgG + dbG * dbG);
        if (distG > 52 && bgS > 0.24) {
          isBandCol[x] = 1;
        }
        continue;
      }
      const [r, g, b] = profile[x];
      const [ph, ps, pv] = hsvProfile[x];
      const dr = r - bodyRgb[0];
      const dg = g - bodyRgb[1];
      const db = b - bodyRgb[2];
      const rgbDist = Math.sqrt(dr * dr + dg * dg + db * db);
      const pLab = rgbToLab(r, g, b);
      const labDist = Math.hypot(
        pLab[0] - bodyLabInit[0],
        pLab[1] - bodyLabInit[1],
        pLab[2] - bodyLabInit[2]
      );
      const hueDiff = Math.min(Math.abs(ph - bgH), 360 - Math.abs(ph - bgH));

      const isSaturatedRing = ps > bgS + 0.16;
      const isDistinctHueRing =
        (hueDiff > 18 && ps > 0.34) ||
        (hueDiff > 24 && ps > 0.18 && (rgbDist > 40 || labDist > 22));
      const isDarkRing = pv < 0.28 || (labDist > 26 && pLab[0] < bodyLabInit[0] - 20);
      const isWarmBodyGloss =
        bodyRgb[0] > bodyRgb[2] + 18 &&
        r > bodyRgb[0] + 10 &&
        g > bodyRgb[1] + 10 &&
        b > bodyRgb[2] + 12 &&
        hueDiff < 16 &&
        r - b >= 18 &&
        ps >= 0.08;
      const isBrightYellowOrWhite =
        !isWarmBodyGloss && pv > 0.78 && (ps > 0.55 || ps < 0.15) && rgbDist > 34;
      const isNeutralRingOnColoredBody =
        !isWarmBodyGloss &&
        bgS > 0.26 &&
        ps < bgS - 0.16 &&
        (rgbDist > 36 || labDist > 22);

      if (
        (rgbDist > 30 || labDist > 21) &&
        (isSaturatedRing ||
          isDistinctHueRing ||
          isDarkRing ||
          isBrightYellowOrWhite ||
          isNeutralRingOnColoredBody)
      ) {
        isBandCol[x] = 1;
      }
    }

    // Close specular highlight gaps (up to 4px wide) inside a ring along the scan axis
    for (let gap = 1; gap <= 4; gap++) {
      for (let x = xStart + 1; x <= xEnd - gap; x++) {
        if (isBandCol[x - 1] && isBandCol[x + gap]) {
          let allGlareOrGap = true;
          for (let k = x; k < x + gap; k++) {
            if (gap > 1 && !colIsGlare[k] && isBandCol[k]) continue;
            if (gap > 2 && !colIsGlare[k]) {
              allGlareOrGap = false;
              break;
            }
          }
          if (allGlareOrGap) {
            for (let k = x; k < x + gap; k++) {
              isBandCol[k] = 1;
            }
          }
        }
      }
    }

    // Refine local body RGB mean from clean non-band, non-highlight resistor body columns
    let bodySumR = 0;
    let bodySumG = 0;
    let bodySumB = 0;
    let bodyCount = 0;
    for (let x = xStart; x <= xEnd; x++) {
      if (!isBandCol[x] && !colIsGlare[x]) {
        bodySumR += profile[x][0];
        bodySumG += profile[x][1];
        bodySumB += profile[x][2];
        bodyCount++;
      }
    }
    if (bodyCount >= 8) {
      bodyRgb = [
        bodySumR / bodyCount,
        bodySumG / bodyCount,
        bodySumB / bodyCount,
      ];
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
          // Reject isolated pure-glare blotches on beige carbon bodies that have zero pigment columns
          let nonGlareCols = 0;
          for (let k = segStart; k <= segEnd; k++) {
            if (!colIsGlare[k]) nonGlareCols++;
          }
          if (nonGlareCols > 0 || bgS > 0.28) {
            rawSegments.push({
              x1: segStart,
              x2: segEnd,
              nonGlareCols,
              pureGlare: nonGlareCols === 0,
            });
          }
        }
      }
    }

    const merged = [];
    for (const seg of rawSegments) {
      if (merged.length > 0 && seg.x1 - merged[merged.length - 1].x2 <= 5) {
        merged[merged.length - 1].x2 = seg.x2;
        merged[merged.length - 1].nonGlareCols =
          (merged[merged.length - 1].nonGlareCols || 0) + (seg.nonGlareCols || 0);
        merged[merged.length - 1].pureGlare =
          Boolean(merged[merged.length - 1].pureGlare) && Boolean(seg.pureGlare);
      } else {
        merged.push({ ...seg });
      }
    }

    const rawBlueBody =
      (bodyRgb[2] > bodyRgb[0] * 0.82 && bodyRgb[1] > 110 && bodyRgb[2] > bodyRgb[0] + 6) ||
      (bodyRgb[2] > 120 && bodyRgb[0] < 160);
    const bodyPrelimBlue = forcedBodyType ? forcedBodyType === "metal" : rawBlueBody;
    const minKeepBands = bodyPrelimBlue ? 5 : 4;
    const filteredMerged =
      merged.length > minKeepBands && merged.filter((s) => !s.pureGlare).length >= minKeepBands
        ? merged.filter((s) => !s.pureGlare)
        : merged;

    const segments = filteredMerged.map((seg) => {
      const w = seg.x2 - seg.x1 + 1;
      const c1 = seg.x1 + Math.floor(w * 0.15);
      const c2 = Math.max(c1, seg.x2 - Math.floor(w * 0.15));

      // Suppress specular highlight columns (V > 0.88 && S < 0.22) inside the segment
      let sr = 0;
      let sg = 0;
      let sb = 0;
      let n = 0;
      for (let k = c1; k <= c2; k++) {
        if (!colIsGlare[k] && !isSpecularHighlight(profile[k][0], profile[k][1], profile[k][2])) {
          sr += profile[k][0];
          sg += profile[k][1];
          sb += profile[k][2];
          n++;
        }
      }
      // If inner core was covered by specular glare, check full segment width for non-glare pigment columns
      if (n === 0) {
        for (let k = seg.x1; k <= seg.x2; k++) {
          if (!colIsGlare[k] && !isSpecularHighlight(profile[k][0], profile[k][1], profile[k][2])) {
            sr += profile[k][0];
            sg += profile[k][1];
            sb += profile[k][2];
            n++;
          }
        }
      }
      // Only fall back to glare-damped pixels if the entire band is genuinely bright neutral (e.g. White band)
      if (n === 0) {
        for (let k = c1; k <= c2; k++) {
          sr += profile[k][0];
          sg += profile[k][1];
          sb += profile[k][2];
          n++;
        }
      }

      const avgRgb = [sr / Math.max(1, n), sg / Math.max(1, n), sb / Math.max(1, n)];
      const [, segS, segV] = rgbToHsv(avgRgb[0], avgRgb[1], avgRgb[2]);
      const bodyContrast = Math.hypot(
        avgRgb[0] - bodyRgb[0],
        avgRgb[1] - bodyRgb[1],
        avgRgb[2] - bodyRgb[2]
      );
      const glarePenalty = seg.pureGlare || (segV > 0.84 && segS < 0.22) ? 0.25 : 1;
      const pigmentWeight = Math.max(1, seg.nonGlareCols || 0);
      const bandStrength = bodyContrast * (1 + segS) * Math.min(2.2, 0.7 + pigmentWeight * 0.2) * glarePenalty;
      return {
        x1: seg.x1,
        x2: seg.x2,
        centerX: Math.round((seg.x1 + seg.x2) / 2),
        rgb: avgRgb,
        pureGlare: Boolean(seg.pureGlare),
        bandStrength,
        previewColor: classifyHsvBand(avgRgb, false, bodyRgb),
      };
    });

    const isBlueBody = rawBlueBody;
    const effectiveBlueBody = forcedBodyType ? forcedBodyType === "metal" : isBlueBody;
    const minSegmentsRequired = forcedBodyType === "metal" ? 4 : 3;

    // Count distinct band/pad excursions with hysteresis (immune to bilinear upscale ramps)
    // to reject multi-pin headers (> 6 bands / pad cycles along the longitudinal axis)
    let bandExcursions = 0;
    let inExcursion = false;
    for (let x = xStart; x <= xEnd; x++) {
      if (colIsGlare[x]) continue;
      const [r, g, b] = profile[x];
      const distBody = Math.hypot(r - bodyRgb[0], g - bodyRgb[1], b - bodyRgb[2]);
      if (!inExcursion && distBody > 36) {
        inExcursion = true;
        bandExcursions++;
      } else if (inExcursion && distBody < 22) {
        inExcursion = false;
      }
    }

    const rawNonGlareCount = rawSegments.filter((s) => !s.pureGlare).length;
    const tooManyTransitions =
      segments.length > 6 || rawNonGlareCount > 6 || bandExcursions > 6;

    // Reject dark plastic pin-header housings with uniform gold/silver pads
    const bodyLum = 0.299 * bodyRgb[0] + 0.587 * bodyRgb[1] + 0.114 * bodyRgb[2];
    const [, bodySatFinal] = rgbToHsv(bodyRgb[0], bodyRgb[1], bodyRgb[2]);
    let darkHousingCols = 0;
    const spanCols = Math.max(1, xEnd - xStart + 1);
    for (let x = xStart; x <= xEnd; x++) {
      if (hsvProfile[x][2] < 0.30 && hsvProfile[x][1] < 0.34) {
        darkHousingCols++;
      }
    }
    const darkHousingFrac = darkHousingCols / spanCols;
    const brightSegs = segments.filter((s) => {
      const [, , sv] = rgbToHsv(s.rgb[0], s.rgb[1], s.rgb[2]);
      return sv >= 0.32;
    });
    let uniformMetallicPads = false;
    if (brightSegs.length >= 3) {
      let maxPairDist = 0;
      for (let i = 0; i < brightSegs.length; i++) {
        for (let j = i + 1; j < brightSegs.length; j++) {
          const d = Math.hypot(
            brightSegs[i].rgb[0] - brightSegs[j].rgb[0],
            brightSegs[i].rgb[1] - brightSegs[j].rgb[1],
            brightSegs[i].rgb[2] - brightSegs[j].rgb[2]
          );
          if (d > maxPairDist) maxPairDist = d;
        }
      }
      uniformMetallicPads = maxPairDist <= 30;
    }
    const isPinHeaderPattern =
      tooManyTransitions ||
      (bodyLum < 75 && bodySatFinal < 0.28) ||
      (darkHousingFrac >= 0.32 && uniformMetallicPads);

    if (segments.length < minSegmentsRequired || isPinHeaderPattern) {
      return {
        detected: false,
        tooManyBands: tooManyTransitions,
        pinHeaderRejected: isPinHeaderPattern,
        segmentCount: segments.length,
        bandExcursions,
        segments,
        bodyRgb,
        isBlueBody,
        xStart,
        xEnd,
        yMin,
        yMax,
      };
    }

    const use5Bands =
      forcedBodyType === "carbon"
        ? false
        : forcedBodyType === "metal"
          ? true
          : (effectiveBlueBody && segments.length >= 4) || (!effectiveBlueBody && segments.length >= 5);
    let bandMode = use5Bands ? 5 : 4;
    let bodyType = forcedBodyType || (use5Bands ? "metal" : effectiveBlueBody ? "metal" : "carbon");
    let bands = ["yellow", "violet", "red", "gold", "brown"];

    const selectTopSegmentsInOrder = (segs, limit) => {
      if (segs.length <= limit) return segs.slice();
      return segs
        .slice()
        .sort((a, b) => (b.bandStrength || 0) - (a.bandStrength || 0))
        .slice(0, limit)
        .sort((a, b) => a.x1 - b.x1);
    };

    if (use5Bands) {
      let picked = selectTopSegmentsInOrder(segments, 5);
      if (picked.length === 5) {
        const gapLeft = picked[1].centerX - picked[0].centerX;
        const gapRight = picked[4].centerX - picked[3].centerX;
        if (gapLeft > gapRight * 1.3) {
          picked = picked.slice().reverse();
        }
      }
      const r1 = rankBandColors(picked[0].rgb, bodyRgb, "digit1");
      const r2 = rankBandColors(picked[1].rgb, bodyRgb, "digit");
      const r3 = rankBandColors(picked[2].rgb, bodyRgb, "digit");
      const r4 = picked[3] ? rankBandColors(picked[3].rgb, bodyRgb, "mult") : [{ key: "brown" }];
      const r5 = picked[4]
        ? rankBandColors(picked[4].rgb, bodyRgb, "tol")
        : [{ key: effectiveBlueBody ? "brown" : "gold" }];

      bands = [
        r1[0]?.key || "brown",
        r2[0]?.key || "black",
        r3[0]?.key || "black",
        r4[0]?.key || "brown",
        r5[0]?.key || "brown",
      ];
    } else {
      let picked = selectTopSegmentsInOrder(segments, 4);
      if (picked.length === 4) {
        const gapLeft = picked[1].centerX - picked[0].centerX;
        const gapRight = picked[3].centerX - picked[2].centerX;
        const leftAnchor = goldSilverAnchorMargin(picked[0].rgb, bodyRgb);
        const rightAnchor = goldSilverAnchorMargin(picked[3].rgb, bodyRgb);

        // Prefer Gold / Silver on Band 4 as primary direction anchor for 4-band resistors
        if (leftAnchor > 1.5 && leftAnchor > rightAnchor + 5) {
          picked = picked.slice().reverse();
        } else if (rightAnchor > 1.5 && rightAnchor > leftAnchor + 5) {
          // Keep forward: Band 4 already holds the Gold/Silver tolerance anchor
        } else if (gapLeft > gapRight * 1.35) {
          picked = picked.slice().reverse();
        } else if (Math.abs(gapLeft - gapRight) <= Math.max(gapLeft, gapRight) * 0.25) {
          // Symmetric gaps without distinct metallic anchor: prefer direction yielding an E24 mantissa
          const fwdD1 = rankBandColors(picked[0].rgb, bodyRgb, "digit1")[0]?.color?.digit ?? 0;
          const fwdD2 = rankBandColors(picked[1].rgb, bodyRgb, "digit")[0]?.color?.digit ?? 0;
          const revD1 = rankBandColors(picked[3].rgb, bodyRgb, "digit1")[0]?.color?.digit ?? 0;
          const revD2 = rankBandColors(picked[2].rgb, bodyRgb, "digit")[0]?.color?.digit ?? 0;
          const fwdIsE24 = E24_MANTISSAS.has(fwdD1 * 10 + fwdD2);
          const revIsE24 = E24_MANTISSAS.has(revD1 * 10 + revD2);
          if (!fwdIsE24 && revIsE24) {
            picked = picked.slice().reverse();
          }
        }
      } else if (picked.length === 3) {
        const distLeft = picked[0].centerX - xStart;
        const distRight = xEnd - picked[2].centerX;
        if (distLeft > distRight * 1.4) {
          picked = picked.slice().reverse();
        }
      }

      const r1 = rankBandColors(picked[0].rgb, bodyRgb, "digit1");
      const r2 = rankBandColors(picked[1].rgb, bodyRgb, "digit");
      const r3 = rankBandColors(picked[2].rgb, bodyRgb, "mult");
      const r4 = picked[3] ? rankBandColors(picked[3].rgb, bodyRgb, "tol") : [{ key: "gold", dist: 0 }];

      let b0Key = r1[0]?.key || "red";
      let b1Key = r2[0]?.key || "red";
      let b2Key = r3[0]?.key || "brown";
      const b3Key = r4[0]?.key || "gold";

      // E24 Plausibility Snapping ONLY when color match is genuinely close to an exact E24 pair
      const d0Top = COLOR_BY_KEY[b0Key]?.digit ?? 2;
      const d1Top = COLOR_BY_KEY[b1Key]?.digit ?? 2;
      const rawMantissa = d0Top * 10 + d1Top;

      if (!E24_MANTISSAS.has(rawMantissa)) {
        const topDist0 = r1[0]?.dist ?? 99;
        const topDist1 = r2[0]?.dist ?? 99;
        const margin0 = (r1[1]?.dist ?? 99) - topDist0;
        const margin1 = (r2[1]?.dist ?? 99) - topDist1;
        const uncertain =
          margin0 < 22 || margin1 < 22 || topDist0 > 18 || topDist1 > 18;

        if (uncertain) {
          let bestPairScore = Infinity;
          let bestPair = null;
          const cands0 = r1.filter((c) => c.dist - topDist0 <= 20).slice(0, 4);
          const cands1 = r2.filter((c) => c.dist - topDist1 <= 20).slice(0, 4);
          for (const c0 of cands0) {
            for (const c1 of cands1) {
              const m = (c0.color.digit ?? 0) * 10 + (c1.color.digit ?? 0);
              if (E24_MANTISSAS.has(m)) {
                const score = c0.dist + c1.dist;
                if (score < bestPairScore) {
                  bestPairScore = score;
                  bestPair = [c0.key, c1.key];
                }
              }
            }
          }
          if (bestPair) {
            b0Key = bestPair[0];
            b1Key = bestPair[1];
          }
        }
      }

      bands = [b0Key, b1Key, b2Key, b3Key, "brown"];
    }

    const calc = calculateFromBands(bands, bandMode, bodyType);
    return {
      detected: true,
      segmentCount: segments.length,
      bandExcursions,
      segments,
      bodyRgb,
      isBlueBody,
      xStart,
      xEnd,
      yMin,
      yMax,
      plausibleE24: isPlausiblePreScanE24(calc.ohms, bandMode, effectiveBlueBody),
      ...calc,
    };
  }

  function measureHorizSpan(mask, w, y, x, limit) {
    const rowOff = y * w;
    if (!mask[rowOff + x]) return 0;
    let span = 1;
    for (let xx = x - 1; xx >= 0 && span < limit; xx--) {
      if (!mask[rowOff + xx]) break;
      span++;
    }
    for (let xx = x + 1; xx < w && span < limit; xx++) {
      if (!mask[rowOff + xx]) break;
      span++;
    }
    return span;
  }

  function measureVertSpan(mask, w, h, x, y, limit) {
    if (!mask[y * w + x]) return 0;
    let span = 1;
    for (let yy = y - 1; yy >= 0 && span < limit; yy--) {
      if (!mask[yy * w + x]) break;
      span++;
    }
    for (let yy = y + 1; yy < h && span < limit; yy++) {
      if (!mask[yy * w + x]) break;
      span++;
    }
    return span;
  }

  /**
   * 1D directional morphological closing along the local resistor body axis.
   * Bridges central specular glare highlights and dark/neutral rings without merging
   * neighboring parallel resistors across neutral inter-part gaps.
   */
  function closeResistorAxisGaps(mask, w, h, maxCloseGap, maxCrossThickness) {
    const out = new Uint8Array(mask);
    const spanCap = maxCrossThickness + 2;

    // Horizontal pass (bridges gaps along x for horizontal resistor bodies)
    for (let y = 1; y < h - 1; y++) {
      const rowOff = y * w;
      let x = 1;
      while (x < w - 1) {
        if (mask[rowOff + x] || !mask[rowOff + x - 1]) {
          x++;
          continue;
        }
        let xEnd = x;
        while (xEnd < w - 1 && !mask[rowOff + xEnd] && xEnd - x + 1 <= maxCloseGap + 1) {
          xEnd++;
        }
        const gapLen = xEnd - x;
        if (gapLen >= 1 && gapLen <= maxCloseGap && xEnd < w && mask[rowOff + xEnd]) {
          const hasAnchor =
            (x >= 2 && mask[rowOff + x - 2]) || (xEnd + 1 < w && mask[rowOff + xEnd + 1]);
          if (hasAnchor) {
            const vL = measureVertSpan(mask, w, h, x - 1, y, spanCap);
            const vR = measureVertSpan(mask, w, h, xEnd, y, spanCap);
            if (vL <= maxCrossThickness && vR <= maxCrossThickness) {
              for (let k = x; k < xEnd; k++) {
                out[rowOff + k] = 1;
              }
            }
          }
        }
        x = Math.max(x + 1, xEnd);
      }
    }

    // Vertical pass (bridges gaps along y for vertical resistor bodies)
    for (let x = 1; x < w - 1; x++) {
      let y = 1;
      while (y < h - 1) {
        if (mask[y * w + x] || !mask[(y - 1) * w + x]) {
          y++;
          continue;
        }
        let yEnd = y;
        while (yEnd < h - 1 && !mask[yEnd * w + x] && yEnd - y + 1 <= maxCloseGap + 1) {
          yEnd++;
        }
        const gapLen = yEnd - y;
        if (gapLen >= 1 && gapLen <= maxCloseGap && yEnd < h && mask[yEnd * w + x]) {
          const hasAnchor =
            (y >= 2 && mask[(y - 2) * w + x]) || (yEnd + 1 < h && mask[(yEnd + 1) * w + x]);
          if (hasAnchor) {
            const hT = measureHorizSpan(mask, w, y - 1, x, spanCap);
            const hB = measureHorizSpan(mask, w, yEnd, x, spanCap);
            if (hT <= maxCrossThickness && hB <= maxCrossThickness) {
              for (let k = y; k < yEnd; k++) {
                out[k * w + x] = 1;
              }
            }
          }
        }
        y = Math.max(y + 1, yEnd);
      }
    }

    return out;
  }

  /**
   * Re-unites collinear resistor body fragments that were split in half by a wide
   * bright specular highlight across the middle of the body cylinder.
   */
  function mergeCollinearBodyFragments(rawBlobs, valArr, satArr, w, maxCrossThickness) {
    const blobs = rawBlobs.map((b) => ({ ...b }));
    const maxThick = Math.round(maxCrossThickness * 1.35);
    let mergedAny = true;

    while (mergedAny) {
      mergedAny = false;
      for (let i = 0; i < blobs.length && !mergedAny; i++) {
        const a = blobs[i];
        const aw = a.maxX - a.minX + 1;
        const ah = a.maxY - a.minY + 1;

        for (let j = i + 1; j < blobs.length; j++) {
          const b = blobs[j];
          const bw = b.maxX - b.minX + 1;
          const bh = b.maxY - b.minY + 1;

          // Case 1: Vertical body split into top & bottom fragments along y
          const top = a.minY <= b.minY ? a : b;
          const bot = top === a ? b : a;
          const tw = top.maxX - top.minX + 1;
          const th = top.maxY - top.minY + 1;
          const btw = bot.maxX - bot.minX + 1;
          const bth = bot.maxY - bot.minY + 1;
          const ovX = Math.min(top.maxX, bot.maxX) - Math.max(top.minX, bot.minX) + 1;
          const gapY = bot.minY - top.maxY - 1;
          const avgW = (tw + btw) / 2;

          if (
            tw <= maxThick &&
            btw <= maxThick &&
            tw <= th * 1.45 &&
            btw <= bth * 1.45 &&
            Math.max(tw, btw) <= Math.min(tw, btw) * 1.65 &&
            ovX >= Math.min(tw, btw) * 0.6 &&
            gapY >= 0 &&
            gapY <= Math.max(6, Math.round(avgW * 0.95))
          ) {
            const uMinX = Math.min(top.minX, bot.minX);
            const uMaxX = Math.max(top.maxX, bot.maxX);
            const uMinY = Math.min(top.minY, bot.minY);
            const uMaxY = Math.max(top.maxY, bot.maxY);
            const uW = uMaxX - uMinX + 1;
            const uH = uMaxY - uMinY + 1;
            if (uH / Math.max(1, uW) <= 12.0) {
              let bridgeOk = gapY === 0;
              if (!bridgeOk) {
                const gx0 = Math.max(top.minX, bot.minX);
                const gx1 = Math.min(top.maxX, bot.maxX);
                let gTot = 0;
                let gValid = 0;
                for (let yy = top.maxY + 1; yy < bot.minY; yy++) {
                  for (let xx = gx0; xx <= gx1; xx++) {
                    const p = yy * w + xx;
                    gTot++;
                    if (valArr[p] > 0.74 || valArr[p] < 0.34 || satArr[p] > 0.08) gValid++;
                  }
                }
                bridgeOk = gTot === 0 || gValid / gTot >= 0.45;
              }
              if (bridgeOk) {
                a.minX = uMinX;
                a.maxX = uMaxX;
                a.minY = uMinY;
                a.maxY = uMaxY;
                a.area = a.area + b.area + Math.max(0, gapY) * Math.max(1, ovX);
                blobs.splice(j, 1);
                mergedAny = true;
                break;
              }
            }
          }

          // Case 2: Horizontal body split into left & right fragments along x
          const left = a.minX <= b.minX ? a : b;
          const right = left === a ? b : a;
          const lw = left.maxX - left.minX + 1;
          const lh = left.maxY - left.minY + 1;
          const rw = right.maxX - right.minX + 1;
          const rh = right.maxY - right.minY + 1;
          const ovY = Math.min(left.maxY, right.maxY) - Math.max(left.minY, right.minY) + 1;
          const gapX = right.minX - left.maxX - 1;
          const avgH = (lh + rh) / 2;

          if (
            lh <= maxThick &&
            rh <= maxThick &&
            lh <= lw * 1.45 &&
            rh <= rw * 1.45 &&
            Math.max(lh, rh) <= Math.min(lh, rh) * 1.65 &&
            ovY >= Math.min(lh, rh) * 0.6 &&
            gapX >= 0 &&
            gapX <= Math.max(6, Math.round(avgH * 0.95))
          ) {
            const uMinX = Math.min(left.minX, right.minX);
            const uMaxX = Math.max(left.maxX, right.maxX);
            const uMinY = Math.min(left.minY, right.minY);
            const uMaxY = Math.max(left.maxY, right.maxY);
            const uW = uMaxX - uMinX + 1;
            const uH = uMaxY - uMinY + 1;
            if (uW / Math.max(1, uH) <= 12.0) {
              let bridgeOk = gapX === 0;
              if (!bridgeOk) {
                const gy0 = Math.max(left.minY, right.minY);
                const gy1 = Math.min(left.maxY, right.maxY);
                let gTot = 0;
                let gValid = 0;
                for (let yy = gy0; yy <= gy1; yy++) {
                  for (let xx = left.maxX + 1; xx < right.minX; xx++) {
                    const p = yy * w + xx;
                    gTot++;
                    if (valArr[p] > 0.74 || valArr[p] < 0.34 || satArr[p] > 0.08) gValid++;
                  }
                }
                bridgeOk = gTot === 0 || gValid / gTot >= 0.45;
              }
              if (bridgeOk) {
                a.minX = uMinX;
                a.maxX = uMaxX;
                a.minY = uMinY;
                a.maxY = uMaxY;
                a.area = a.area + b.area + Math.max(0, gapX) * Math.max(1, ovY);
                blobs.splice(j, 1);
                mergedAny = true;
                break;
              }
            }
          }
        }
      }
    }

    return blobs;
  }

  function medianNumeric(values) {
    if (!values || !values.length) return 0;
    const sorted = values.slice().sort((a, b) => a - b);
    const mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 === 1 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
  }

  function close1DBinaryRuns(arr, maxGap) {
    const n = arr.length;
    for (let gap = 1; gap <= maxGap; gap++) {
      for (let i = 1; i + gap < n; i++) {
        if (arr[i - 1] && arr[i + gap]) {
          for (let k = i; k < i + gap; k++) arr[k] = 1;
        }
      }
    }
  }

  /**
   * Stage-0 connected-components detector on RGBA pixel data (with axis-aware glare closing
   * and parallel tape-pitch interpolation for 10-resistor strips).
   * Locates individual beige (4-band carbon) and blue (5-band metal) resistor bodies,
   * whether horizontal or vertical, loose or parallel in a tape strip.
   */
  function sampleZoneContext(rgbaData, lumArr, satArr, w, h, x0, y0, x1, y1) {
    const cx0 = Math.max(0, Math.min(w - 1, Math.round(x0)));
    const cy0 = Math.max(0, Math.min(h - 1, Math.round(y0)));
    const cx1 = Math.max(0, Math.min(w - 1, Math.round(x1)));
    const cy1 = Math.max(0, Math.min(h - 1, Math.round(y1)));
    if (cx1 < cx0 || cy1 < cy0) return null;

    const rVals = [];
    const gVals = [];
    const bVals = [];
    const lumVals = [];
    let darkCount = 0;
    let brightAchromaticCount = 0;
    const total = (cx1 - cx0 + 1) * (cy1 - cy0 + 1);
    if (total < 6) return null;

    for (let yy = cy0; yy <= cy1; yy++) {
      for (let xx = cx0; xx <= cx1; xx++) {
        const p = yy * w + xx;
        const idx = p * 4;
        rVals.push(rgbaData[idx]);
        gVals.push(rgbaData[idx + 1]);
        bVals.push(rgbaData[idx + 2]);
        const lum = lumArr[p];
        const sat = satArr[p];
        lumVals.push(lum);
        if (lum < 95) darkCount++;
        if (lum > 165 && sat < 0.26) brightAchromaticCount++;
      }
    }

    rVals.sort((a, b) => a - b);
    gVals.sort((a, b) => a - b);
    bVals.sort((a, b) => a - b);
    lumVals.sort((a, b) => a - b);
    const mid = Math.floor(lumVals.length / 2);
    const p10 = lumVals[Math.floor(lumVals.length * 0.1)] || 0;
    const p90 = lumVals[Math.min(lumVals.length - 1, Math.floor(lumVals.length * 0.9))] || 0;

    let horizJumpPx = 0;
    let horizPairs = 0;
    let multiJumpRows = 0;
    const rowCount = cy1 - cy0 + 1;
    for (let yy = cy0; yy <= cy1; yy++) {
      let rowJumps = 0;
      for (let xx = cx0; xx < cx1; xx++) {
        horizPairs++;
        if (Math.abs(lumArr[yy * w + xx + 1] - lumArr[yy * w + xx]) > 40) {
          horizJumpPx++;
          rowJumps++;
        }
      }
      if (rowJumps >= 3) multiJumpRows++;
    }

    let vertJumpPx = 0;
    let vertPairs = 0;
    let multiJumpCols = 0;
    const colCount = cx1 - cx0 + 1;
    for (let xx = cx0; xx <= cx1; xx++) {
      let colJumps = 0;
      for (let yy = cy0; yy < cy1; yy++) {
        vertPairs++;
        if (Math.abs(lumArr[(yy + 1) * w + xx] - lumArr[yy * w + xx]) > 40) {
          vertJumpPx++;
          colJumps++;
        }
      }
      if (colJumps >= 3) multiJumpCols++;
    }

    const horizEdges = horizPairs > 0 ? horizJumpPx / horizPairs : 0;
    const vertEdges = vertPairs > 0 ? vertJumpPx / vertPairs : 0;
    const multiJumpLines =
      rowCount + colCount > 0 ? (multiJumpRows + multiJumpCols) / (rowCount + colCount) : 0;
    const lumSpread = p90 - p10;
    const darkFrac = darkCount / total;
    const brightTextFrac = brightAchromaticCount / total;
    const hasSilkNoise =
      (horizEdges > 0.12 && vertEdges > 0.08 && lumSpread > 70) ||
      (multiJumpLines >= 0.18 && lumSpread > 75);

    return {
      medR: rVals[mid] || 0,
      medG: gVals[mid] || 0,
      medB: bVals[mid] || 0,
      medLum: lumVals[mid] || 0,
      lumSpread,
      horizEdges,
      vertEdges,
      multiJumpLines,
      darkFrac,
      brightTextFrac,
      hasSilkNoise,
    };
  }

  function locateResistorBodiesInRgba(rgbaData, w, h, srcW, srcH) {
    const scaleX = w / Math.max(1, srcW);
    const scaleY = h / Math.max(1, srcH);
    const scaleRef = Math.max(1, Math.max(w, h) / 320);

    const rawMask = new Uint8Array(w * h);
    const isGreenMat = new Uint8Array(w * h);
    const lumArr = new Float32Array(w * h);
    const satArr = new Float32Array(w * h);
    const hueArr = new Float32Array(w * h);
    const valArr = new Float32Array(w * h);
    const bgLums = [];

    const borderX = Math.max(4, Math.round(w * 0.07));
    const borderY = Math.max(4, Math.round(h * 0.07));
    let greenCandCount = 0;
    let borderGreenCount = 0;
    let borderTotal = 0;
    const greenSampleR = [];
    const greenSampleG = [];
    const greenSampleB = [];

    for (let y = 0; y < h; y++) {
      const onBorderY = y < borderY || y >= h - borderY;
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

        const onBorder = onBorderY || x < borderX || x >= w - borderX;
        if (onBorder) borderTotal++;
        if (hv >= 72 && hv <= 175 && g > r + 8 && g > b + 4 && v >= 0.12 && v <= 0.84) {
          greenCandCount++;
          if (onBorder) borderGreenCount++;
          if ((p & 15) === 0) {
            greenSampleR.push(r);
            greenSampleG.push(g);
            greenSampleB.push(b);
          }
        }
      }
    }

    // Cutting-mat safe background modeling: NEVER ban dark ESD mats or green cutting mats globally,
    // while preventing a green cutting mat surface from flooding rawMask via s > 0.35.
    const totalPixels = Math.max(1, w * h);
    const hasGreenMatBg =
      greenCandCount / totalPixels >= 0.14 ||
      (borderTotal > 0 && borderGreenCount / borderTotal >= 0.24);
    const greenMedR = hasGreenMatBg ? medianNumeric(greenSampleR) : 0;
    const greenMedG = hasGreenMatBg ? medianNumeric(greenSampleG) : 0;
    const greenMedB = hasGreenMatBg ? medianNumeric(greenSampleB) : 0;

    for (let p = 0; p < w * h; p++) {
      const idx = p * 4;
      const r = rgbaData[idx];
      const g = rgbaData[idx + 1];
      const b = rgbaData[idx + 2];
      const hv = hueArr[p];
      const s = satArr[p];
      const v = valArr[p];
      const lum = lumArr[p];

      if (hasGreenMatBg) {
        const distGreen = Math.hypot(r - greenMedR, g - greenMedG, b - greenMedB);
        if (
          distGreen <= 42 ||
          (hv >= 72 && hv <= 175 && g > r + 8 && g > b + 4 && v >= 0.12 && v <= 0.84)
        ) {
          isGreenMat[p] = 1;
        }
      }

      const isWarmBeigeBody = r > b + 15 && s > 0.18;
      const isBlueMetalBody = b > r + 15 && s > 0.22;
      if (!isGreenMat[p] && v > 0.22 && (isWarmBeigeBody || isBlueMetalBody || s > 0.35)) {
        rawMask[p] = 1;
      }

      const isLightNeutralBg = lum > 110 && s < 0.28;
      const isDarkNeutralBg = lum <= 110 && s < 0.35 && !rawMask[p];
      if (isLightNeutralBg || isDarkNeutralBg || isGreenMat[p]) {
        if ((p & 7) === 0) bgLums.push(lum);
      }
    }

    const isCleanBgPx = (p) =>
      Boolean(
        isGreenMat[p] ||
          (lumArr[p] > 110 && satArr[p] < 0.28) ||
          (lumArr[p] <= 110 && satArr[p] < 0.35 && !rawMask[p])
      );

    const maxCloseGap = Math.max(4, Math.min(8, Math.round(5 * scaleRef)));
    const maxCrossThickness = Math.max(18, Math.round(24 * scaleRef));
    const mask = closeResistorAxisGaps(rawMask, w, h, maxCloseGap, maxCrossThickness);

    const visited = new Uint8Array(w * h);
    const rawBlobs = [];
    const q = new Int32Array(w * h);
    const minFragArea = Math.max(14, Math.round(16 * scaleRef * scaleRef));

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

        if (area >= minFragArea && area / (w * h) <= 0.32) {
          rawBlobs.push({ minX, maxX, minY, maxY, area });
        }
      }
    }

    const mergedBlobs = mergeCollinearBodyFragments(
      rawBlobs,
      valArr,
      satArr,
      w,
      maxCrossThickness
    );

    const minClusterArea = Math.max(55, Math.round(w * h * 0.0011));
    const internalClusters = [];
    let pcbAsymmetryRejects = 0;

    for (const blob of mergedBlobs) {
      const { minX, maxX, minY, maxY, area } = blob;
      const bw = maxX - minX + 1;
      const bh = maxY - minY + 1;
      const aspect = Math.max(bw, bh) / Math.max(1, Math.min(bw, bh));
      const areaFrac = area / (w * h);
      const touchesBorder = minX <= 0 || maxX >= w - 1 || minY <= 0 || maxY >= h - 1;

      if (!touchesBorder && area >= minClusterArea && areaFrac <= 0.32 && aspect >= 1.42 && aspect <= 5.5) {
        const isVert = bh > bw * 1.15;
        const bodyLen = isVert ? bh : bw;
        const bodyThick = isVert ? bw : bh;
        const pad = Math.max(3, Math.round(bodyThick * 0.35));
        let flankTotal = 0;
        let flankBg = 0;
        if (isVert) {
          const y0 = minY + Math.floor(bh * 0.2);
          const y1 = maxY - Math.floor(bh * 0.2);
          for (let yy = y0; yy <= y1; yy++) {
            for (let xx = Math.max(0, minX - pad); xx < minX; xx++) {
              const p = yy * w + xx;
              flankTotal++;
              if (isCleanBgPx(p)) flankBg++;
            }
            for (let xx = maxX + 1; xx <= Math.min(w - 1, maxX + pad); xx++) {
              const p = yy * w + xx;
              flankTotal++;
              if (isCleanBgPx(p)) flankBg++;
            }
          }
        } else {
          const x0 = minX + Math.floor(bw * 0.2);
          const x1 = maxX - Math.floor(bw * 0.2);
          for (let xx = x0; xx <= x1; xx++) {
            for (let yy = Math.max(0, minY - pad); yy < minY; yy++) {
              const p = yy * w + xx;
              flankTotal++;
              if (isCleanBgPx(p)) flankBg++;
            }
            for (let yy = maxY + 1; yy <= Math.min(h - 1, maxY + pad); yy++) {
              const p = yy * w + xx;
              flankTotal++;
              if (isCleanBgPx(p)) flankBg++;
            }
          }
        }
        if (flankTotal > 0 && flankBg / flankTotal < 0.35) continue;

        // Background-Symmetry & PCB Silkscreen Check (both longitudinal ends + lateral PCB-edge flanks)
        const endSpan = Math.max(6, Math.min(28, Math.round(bodyLen * 0.30)));
        const endCrossPad = Math.max(2, Math.round(bodyThick * 0.25));
        const endA = isVert
          ? sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX - endCrossPad,
              minY - endSpan,
              maxX + endCrossPad,
              minY - 1
            )
          : sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX - endSpan,
              minY - endCrossPad,
              minX - 1,
              maxY + endCrossPad
            );
        const endB = isVert
          ? sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX - endCrossPad,
              maxY + 1,
              maxX + endCrossPad,
              maxY + endSpan
            )
          : sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              maxX + 1,
              minY - endCrossPad,
              maxX + endSpan,
              maxY + endCrossPad
            );

        if (endA && endB) {
          const endRgbDiff = Math.hypot(
            endA.medR - endB.medR,
            endA.medG - endB.medG,
            endA.medB - endB.medB
          );
          const asymmetricEndPcb =
            endRgbDiff > 60 ||
            (endRgbDiff > 26 && (endA.hasSilkNoise || endB.hasSilkNoise)) ||
            (endA.hasSilkNoise !== endB.hasSilkNoise &&
              Math.max(endA.multiJumpLines, endB.multiJumpLines) >= 0.20 &&
              Math.max(endA.lumSpread, endB.lumSpread) > 80);
          if (asymmetricEndPcb) {
            pcbAsymmetryRejects++;
            continue;
          }
        }

        const sideSpan = Math.max(6, Math.min(24, Math.round(bodyThick * 0.90)));
        const sideInset = Math.floor(bodyLen * 0.1);
        const sideA = isVert
          ? sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX - sideSpan,
              minY + sideInset,
              minX - 1,
              maxY - sideInset
            )
          : sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX + sideInset,
              minY - sideSpan,
              maxX - sideInset,
              minY - 1
            );
        const sideB = isVert
          ? sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              maxX + 1,
              minY + sideInset,
              maxX + sideSpan,
              maxY - sideInset
            )
          : sampleZoneContext(
              rgbaData,
              lumArr,
              satArr,
              w,
              h,
              minX + sideInset,
              maxY + 1,
              maxX - sideInset,
              maxY + sideSpan
            );

        if (sideA && sideB) {
          const sideRgbDiff = Math.hypot(
            sideA.medR - sideB.medR,
            sideA.medG - sideB.medG,
            sideA.medB - sideB.medB
          );
          const isResNeighbor = (st) =>
            (st.medR > st.medB + 15 && st.medLum > 110) || (st.medB > st.medR + 15 && st.medLum > 95);
          const sideASilkPcb = sideA.hasSilkNoise && (sideA.brightTextFrac >= 0.04 || sideA.darkFrac >= 0.30);
          const sideBSilkPcb = sideB.hasSilkNoise && (sideB.brightTextFrac >= 0.04 || sideB.darkFrac >= 0.30);
          const asymmetricFlankPcb =
            (sideASilkPcb !== sideBSilkPcb &&
              (sideRgbDiff > 26 || Math.max(sideA.darkFrac, sideB.darkFrac) >= 0.35)) ||
            (sideRgbDiff > 68 && !isResNeighbor(sideA) && !isResNeighbor(sideB));
          if (asymmetricFlankPcb) {
            pcbAsymmetryRejects++;
            continue;
          }
        }

        let boxTotal = 0;
        let bandLikePixels = 0;
        let blueVotes = 0;
        let warmVotes = 0;
        for (let yy = minY; yy <= maxY; yy++) {
          for (let xx = minX; xx <= maxX; xx++) {
            const p = yy * w + xx;
            const idx = p * 4;
            const r = rgbaData[idx];
            const b = rgbaData[idx + 2];
            boxTotal++;
            if (b > r + 12) blueVotes++;
            else if (r > b + 12) warmVotes++;
            const hv = hueArr[p];
            const sv = satArr[p];
            const vv = valArr[p];
            if (
              (sv > 0.42 && (hv < 14 || hv > 38)) ||
              sv > 0.58 ||
              vv < 0.28 ||
              (vv < 0.52 && sv > 0.38)
            ) {
              bandLikePixels++;
            }
          }
        }
        if (boxTotal > 0 && bandLikePixels / boxTotal < 0.032) continue;

        const cx = (minX + maxX) / 2;
        const cy = (minY + maxY) / 2;
        const distCenter = Math.hypot(cx / w - 0.5, cy / h - 0.5);
        const score = area * (1.2 - distCenter);

        internalClusters.push({
          minX,
          maxX,
          minY,
          maxY,
          isVert,
          isBlue: blueVotes > warmVotes,
          score,
          rowId: -1,
          fromPitchGrid: false,
        });
      }
    }

    if (pcbAsymmetryRejects > 0 && internalClusters.length <= pcbAsymmetryRejects) {
      return [];
    }

    // Gurt-/Raster-Check (Pitch-Interpolation):
    // When >= 3 parallel resistors of similar size are detected, compute median pitch
    // (Δx for vertical, Δy for horizontal) and probe internal gaps + steps before/after
    // the row with slightly relaxed body thresholds while fitting tight body boxes.
    if (internalClusters.length >= 3) {
      const bgLum = bgLums.length ? medianNumeric(bgLums) : 210;
      const metricsOf = (c) => ({
        c,
        stepCenter: c.isVert ? (c.minX + c.maxX) / 2 : (c.minY + c.maxY) / 2,
        stepThick: c.isVert ? c.maxX - c.minX + 1 : c.maxY - c.minY + 1,
        bodyCenter: c.isVert ? (c.minY + c.maxY) / 2 : (c.minX + c.maxX) / 2,
        bodyLen: c.isVert ? c.maxY - c.minY + 1 : c.maxX - c.minX + 1,
      });

      const sortedByStep = internalClusters.map(metricsOf).sort((a, b) => a.stepCenter - b.stepCenter);
      const tapeRows = [];

      for (const m of sortedByStep) {
        let matchedRow = null;
        for (const row of tapeRows) {
          if (row.isVert !== m.c.isVert) continue;
          const last = row.items[row.items.length - 1];
          const thickRatio = m.stepThick / Math.max(1, row.medThick);
          const lenRatio = m.bodyLen / Math.max(1, row.medLen);
          const bodyDiff = Math.abs(m.bodyCenter - last.bodyCenter);
          if (
            thickRatio >= 0.55 &&
            thickRatio <= 1.8 &&
            lenRatio >= 0.58 &&
            lenRatio <= 1.72 &&
            bodyDiff <= Math.max(row.medLen, m.bodyLen) * 0.55
          ) {
            matchedRow = row;
            break;
          }
        }
        if (matchedRow) {
          matchedRow.items.push(m);
          matchedRow.medThick = medianNumeric(matchedRow.items.map((x) => x.stepThick));
          matchedRow.medLen = medianNumeric(matchedRow.items.map((x) => x.bodyLen));
        } else {
          tapeRows.push({
            isVert: m.c.isVert,
            items: [m],
            medThick: m.stepThick,
            medLen: m.bodyLen,
          });
        }
      }

      let nextRowId = 0;
      for (const row of tapeRows) {
        if (row.items.length < 2) continue;
        const rowId = nextRowId++;
        row.items.sort((a, b) => a.stepCenter - b.stepCenter);
        const blueCount = row.items.filter((x) => x.c.isBlue).length;
        const rowIsBlue = blueCount > row.items.length / 2;
        const hasStrictBodyMajority = blueCount !== row.items.length / 2;
        for (const it of row.items) {
          it.c.rowId = rowId;
          if (hasStrictBodyMajority) {
            it.c.isBlue = rowIsBlue;
          }
        }
        if (row.items.length < 3) continue;

        const isVert = row.isVert;
        const medThick = row.medThick;
        const medLen = row.medLen;

        const diffs = [];
        for (let i = 0; i < row.items.length - 1; i++) {
          const d = row.items[i + 1].stepCenter - row.items[i].stepCenter;
          if (d >= medThick * 1.05) diffs.push(d);
        }
        if (diffs.length < 2) continue;

        const sortedDiffs = diffs.slice().sort((a, b) => a - b);
        const candBases = sortedDiffs.slice();
        for (let i = 0; i < sortedDiffs.length; i++) {
          for (let j = i + 1; j < sortedDiffs.length; j++) {
            const diffPair = sortedDiffs[j] - sortedDiffs[i];
            if (diffPair >= medThick * 1.1) candBases.push(diffPair);
          }
        }
        candBases.sort((a, b) => a - b);

        let bestUnitList = null;
        for (const base of candBases) {
          if (base < medThick * 1.08 || base > medLen * 2.4) continue;
          const units = [];
          for (const d of diffs) {
            const k = Math.round(d / base);
            if (k >= 1 && k <= 9 && Math.abs(d / k - base) / base <= 0.26) {
              units.push(d / k);
            }
          }
          if (units.length >= 2 && (!bestUnitList || units.length > bestUnitList.length)) {
            bestUnitList = units;
          }
        }
        if (!bestUnitList || bestUnitList.length < 2) continue;

        const pitch = medianNumeric(bestUnitList);
        if (pitch < medThick * 1.08 || pitch > medLen * 2.4) continue;

        const stepDim = isVert ? w : h;
        const bodyDim = isVert ? h : w;
        const idxAt = (u, t) => (isVert ? t * w + u : u * w + t);

        const isRelaxedResistorPx = (p) => {
          if (isGreenMat[p]) return false;
          const idx = p * 4;
          const r = rgbaData[idx];
          const b = rgbaData[idx + 2];
          const s = satArr[p];
          const v = valArr[p];
          const lum = lumArr[p];
          if (v > 0.14 && r > b + 7 && s > 0.085) return true;
          if (v > 0.14 && b > r + 7 && s > 0.10) return true;
          if (v > 0.12 && s > 0.21) return true;
          if (v <= 0.30 && lum < bgLum - 28) return true;
          if (
            v > 0.16 &&
            (rowIsBlue ? b > r + 4 : r > b + 4) &&
            s > 0.055 &&
            Math.abs(lum - bgLum) > 12
          ) {
            return true;
          }
          return false;
        };

        const probeSlot = (predS, predB) => {
          if (predS < medThick * 0.25 || predS > stepDim - 1 - medThick * 0.25) return null;
          if (predB < medLen * 0.25 || predB > bodyDim - 1 - medLen * 0.25) return null;

          let truncatedIdx = -1;
          for (let eIdx = 0; eIdx < internalClusters.length; eIdx++) {
            const ex = internalClusters[eIdx];
            if (ex.isVert !== isVert) continue;
            const exS = isVert ? (ex.minX + ex.maxX) / 2 : (ex.minY + ex.maxY) / 2;
            const exB = isVert ? (ex.minY + ex.maxY) / 2 : (ex.minX + ex.maxX) / 2;
            const exLen = isVert ? ex.maxY - ex.minY + 1 : ex.maxX - ex.minX + 1;
            if (
              Math.abs(exS - predS) < Math.max(medThick * 0.8, pitch * 0.46) &&
              Math.abs(exB - predB) < medLen * 0.72
            ) {
              // If an existing cluster is a full-length member of this row, slot is already occupied;
              // if it is only a truncated partial-band fragment (< 72% of medLen), allow upgrading it!
              if (ex.rowId === rowId || exLen >= medLen * 0.72) {
                return null;
              }
              truncatedIdx = eIdx;
            }
          }

          const halfU = Math.max(4, Math.min(Math.floor(pitch * 0.45), Math.round(medThick * 0.95)));
          const uMin = Math.max(0, Math.round(predS - halfU));
          const uMax = Math.min(stepDim - 1, Math.round(predS + halfU));
          const halfT = Math.max(8, Math.round(medLen * 0.66));
          const tMin = Math.max(0, Math.round(predB - halfT));
          const tMax = Math.min(bodyDim - 1, Math.round(predB + halfT));
          if (uMax - uMin + 1 < Math.max(4, Math.round(medThick * 0.5))) return null;
          if (tMax - tMin + 1 < Math.max(8, Math.round(medLen * 0.55))) return null;

          const tCore0 = Math.max(tMin, Math.round(predB - medLen * 0.38));
          const tCore1 = Math.min(tMax, Math.round(predB + medLen * 0.38));
          const coreSpan = Math.max(1, tCore1 - tCore0 + 1);

          const uSpanLen = uMax - uMin + 1;
          const uAct = new Uint8Array(uSpanLen);
          const uDensity = new Float32Array(uSpanLen);
          for (let u = uMin; u <= uMax; u++) {
            let cnt = 0;
            for (let t = tCore0; t <= tCore1; t++) {
              if (isRelaxedResistorPx(idxAt(u, t))) cnt++;
            }
            const frac = cnt / coreSpan;
            uDensity[u - uMin] = frac;
            if (frac >= 0.25) uAct[u - uMin] = 1;
          }
          close1DBinaryRuns(uAct, 1);

          const minAllowedThick = Math.max(4, Math.round(medThick * 0.5));
          let bestU = null;
          let bestUDist = Infinity;
          let ru = 0;
          while (ru < uSpanLen) {
            if (!uAct[ru]) {
              ru++;
              continue;
            }
            let ruEnd = ru;
            while (ruEnd + 1 < uSpanLen && uAct[ruEnd + 1]) ruEnd++;
            const runLen = ruEnd - ru + 1;
            if (runLen >= minAllowedThick) {
              const centerU = uMin + (ru + ruEnd) / 2;
              const dist = Math.abs(centerU - predS);
              if (dist < bestUDist) {
                bestUDist = dist;
                bestU = [uMin + ru, uMin + ruEnd];
              }
            }
            ru = ruEnd + 1;
          }
          if (!bestU) return null;

          let [u1, u2] = bestU;
          const maxAllowedThick = Math.max(minAllowedThick + 2, Math.round(medThick * 1.42));
          if (u2 - u1 + 1 > maxAllowedThick) {
            const winW = Math.max(minAllowedThick, Math.round(medThick * 1.08));
            let peakSum = -1;
            let peakStart = u1;
            for (let sU = u1; sU + winW - 1 <= u2; sU++) {
              let sum = 0;
              for (let k = sU; k < sU + winW; k++) sum += uDensity[k - uMin];
              if (sum > peakSum) {
                peakSum = sum;
                peakStart = sU;
              }
            }
            u1 = peakStart;
            u2 = peakStart + winW - 1;
          }

          const tightThick = u2 - u1 + 1;
          const tSpanLen = tMax - tMin + 1;
          const tAct = new Uint8Array(tSpanLen);
          const tDensity = new Float32Array(tSpanLen);
          for (let t = tMin; t <= tMax; t++) {
            let cnt = 0;
            for (let u = u1; u <= u2; u++) {
              if (isRelaxedResistorPx(idxAt(u, t))) cnt++;
            }
            const frac = cnt / tightThick;
            tDensity[t - tMin] = frac;
            if (frac >= 0.30) tAct[t - tMin] = 1;
          }
          close1DBinaryRuns(tAct, Math.max(6, Math.round(tightThick * 0.95)));

          const minAllowedLen = Math.max(8, Math.round(medLen * 0.56));
          const overlapMinT = predB - medLen * 0.38;
          const overlapMaxT = predB + medLen * 0.38;
          let bestT = null;
          let bestTLen = 0;
          let rt = 0;
          while (rt < tSpanLen) {
            if (!tAct[rt]) {
              rt++;
              continue;
            }
            let rtEnd = rt;
            while (rtEnd + 1 < tSpanLen && tAct[rtEnd + 1]) rtEnd++;
            const absT1 = tMin + rt;
            const absT2 = tMin + rtEnd;
            const runLen = absT2 - absT1 + 1;
            if (runLen >= minAllowedLen && absT2 >= overlapMinT && absT1 <= overlapMaxT) {
              if (runLen > bestTLen) {
                bestTLen = runLen;
                bestT = [absT1, absT2];
              }
            }
            rt = rtEnd + 1;
          }
          if (!bestT) return null;

          let [t1, t2] = bestT;
          const maxAllowedLen = Math.max(minAllowedLen + 4, Math.round(medLen * 1.35));
          if (t2 - t1 + 1 > maxAllowedLen) {
            const winL = Math.max(minAllowedLen, Math.round(medLen));
            let bestScore = -1;
            let bestStart = t1;
            for (let sT = t1; sT + winL - 1 <= t2; sT++) {
              let sum = 0;
              for (let k = sT; k < sT + winL; k++) sum += tDensity[k - tMin];
              const centerBias = 1 - Math.abs(sT + winL / 2 - predB) / Math.max(1, medLen * 1.5);
              const sc = sum * Math.max(0.5, centerBias);
              if (sc > bestScore) {
                bestScore = sc;
                bestStart = sT;
              }
            }
            t1 = bestStart;
            t2 = bestStart + winL - 1;
          }

          const tightLen = t2 - t1 + 1;
          const flankPad = Math.max(2, Math.round(tightThick * 0.35));
          const fT0 = t1 + Math.floor(tightLen * 0.2);
          const fT1 = t2 - Math.floor(tightLen * 0.2);
          let flankTot = 0;
          let flankNeut = 0;
          for (let t = fT0; t <= fT1; t++) {
            for (let u = Math.max(0, u1 - flankPad); u < u1; u++) {
              const p = idxAt(u, t);
              flankTot++;
              if (isCleanBgPx(p)) flankNeut++;
            }
            for (let u = u2 + 1; u <= Math.min(stepDim - 1, u2 + flankPad); u++) {
              const p = idxAt(u, t);
              flankTot++;
              if (isCleanBgPx(p)) flankNeut++;
            }
          }
          if (flankTot > 0 && flankNeut / flankTot < 0.20) return null;

          let actCnt = 0;
          let bandCnt = 0;
          let minRowLum = 255;
          let maxRowLum = 0;
          let minRowSat = 1;
          let maxRowSat = 0;
          for (let t = t1; t <= t2; t++) {
            let lSum = 0;
            let sSum = 0;
            for (let u = u1; u <= u2; u++) {
              const p = idxAt(u, t);
              if (isRelaxedResistorPx(p)) actCnt++;
              const hv = hueArr[p];
              const sv = satArr[p];
              const vv = valArr[p];
              if ((sv > 0.28 && (hv < 16 || hv > 36)) || sv > 0.45 || vv < 0.32) {
                bandCnt++;
              }
              lSum += lumArr[p];
              sSum += satArr[p];
            }
            const mLum = lSum / tightThick;
            const mSat = sSum / tightThick;
            if (mLum < minRowLum) minRowLum = mLum;
            if (mLum > maxRowLum) maxRowLum = mLum;
            if (mSat < minRowSat) minRowSat = mSat;
            if (mSat > maxRowSat) maxRowSat = mSat;
          }

          const boxArea = tightThick * tightLen;
          if (actCnt / Math.max(1, boxArea) < 0.36) return null;
          if (
            bandCnt / Math.max(1, boxArea) < 0.015 &&
            maxRowLum - minRowLum < 15 &&
            maxRowSat - minRowSat < 0.12
          ) {
            return null;
          }

          const minX = isVert ? u1 : t1;
          const maxX = isVert ? u2 : t2;
          const minY = isVert ? t1 : u1;
          const maxY = isVert ? t2 : u2;
          return {
            minX,
            maxX,
            minY,
            maxY,
            isVert,
            isBlue: rowIsBlue,
            score: boxArea,
            rowId,
            fromPitchGrid: true,
            replacesIdx: truncatedIdx,
          };
        };

        const commitProbedCluster = (found) => {
          if (!found) return false;
          // Absorb any partial single-band fragments enclosed within the recovered full resistor body
          const fArea = (found.maxX - found.minX + 1) * (found.maxY - found.minY + 1);
          for (let idx = internalClusters.length - 1; idx >= 0; idx--) {
            const ex = internalClusters[idx];
            if (ex.rowId === rowId) continue;
            const ix0 = Math.max(found.minX, ex.minX);
            const iy0 = Math.max(found.minY, ex.minY);
            const ix1 = Math.min(found.maxX, ex.maxX);
            const iy1 = Math.min(found.maxY, ex.maxY);
            if (ix1 >= ix0 && iy1 >= iy0) {
              const inter = (ix1 - ix0 + 1) * (iy1 - iy0 + 1);
              const exArea = Math.max(1, (ex.maxX - ex.minX + 1) * (ex.maxY - ex.minY + 1));
              if (exArea < fArea * 0.65 && inter / exArea >= 0.75) {
                internalClusters.splice(idx, 1);
              }
            }
          }
          internalClusters.push(found);
          return true;
        };

        const first = row.items[0];
        const last = row.items[row.items.length - 1];
        const rawSlope =
          last.stepCenter > first.stepCenter + 1
            ? (last.bodyCenter - first.bodyCenter) / (last.stepCenter - first.stepCenter)
            : 0;
        const slope = Math.max(-0.35, Math.min(0.35, rawSlope));
        let rowCountNow = row.items.length;

        // 1) Probe internal gaps between consecutive detected resistors in the row
        for (let i = 0; i < row.items.length - 1; i++) {
          const a = row.items[i];
          const b = row.items[i + 1];
          const span = b.stepCenter - a.stepCenter;
          const k = Math.round(span / pitch);
          if (k >= 2 && k <= 9 && Math.abs(span / k - pitch) / pitch <= 0.28) {
            for (let step = 1; step < k; step++) {
              const predS = a.stepCenter + (span * step) / k;
              const predB = a.bodyCenter + ((b.bodyCenter - a.bodyCenter) * step) / k;
              const found = probeSlot(predS, predB);
              if (commitProbedCluster(found)) {
                rowCountNow++;
              }
            }
          }
        }

        // 2) Probe step(s) before the start of the row
        for (let step = 1; step <= 4 && rowCountNow < 12; step++) {
          const predS = first.stepCenter - step * pitch;
          const predB = first.bodyCenter - step * pitch * slope;
          const found = probeSlot(predS, predB);
          if (!commitProbedCluster(found)) break;
          rowCountNow++;
        }

        // 3) Probe step(s) after the end of the row
        for (let step = 1; step <= 4 && rowCountNow < 12; step++) {
          const predS = last.stepCenter + step * pitch;
          const predB = last.bodyCenter + step * pitch * slope;
          const found = probeSlot(predS, predB);
          if (!commitProbedCluster(found)) break;
          rowCountNow++;
        }
      }
    }

    const clusters = internalClusters.map((c) => ({
      x1: Math.max(0, Math.round(c.minX / scaleX)),
      y1: Math.max(0, Math.round(c.minY / scaleY)),
      x2: Math.min(srcW, Math.round((c.maxX + 1) / scaleX)),
      y2: Math.min(srcH, Math.round((c.maxY + 1) / scaleY)),
      vertical: c.isVert,
      isBlue: Boolean(c.isBlue),
      score: c.score,
      rowId: c.rowId,
      fromPitchGrid: Boolean(c.fromPitchGrid),
    }));

    clusters.sort((a, b) => {
      if (!a.vertical && !b.vertical) {
        const cxA = (a.x1 + a.x2) / 2;
        const cxB = (b.x1 + b.x2) / 2;
        if (Math.abs(cxA - cxB) <= Math.max(1, srcW * 0.18)) {
          return a.y1 - b.y1;
        }
      }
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

  function resolveSourceDimensions(sourceEl, srcW, srcH) {
    if (srcW > 0 && srcH > 0) {
      return { w0: srcW, h0: srcH };
    }
    if (!sourceEl) {
      return { w0: 0, h0: 0 };
    }
    const isImgTag = Boolean(sourceEl.tagName && String(sourceEl.tagName).toUpperCase() === "IMG");
    if (isImgTag) {
      return {
        w0: Number(sourceEl.naturalWidth) || 0,
        h0: Number(sourceEl.naturalHeight) || 0,
      };
    }
    return {
      w0: Number(sourceEl.naturalWidth || sourceEl.videoWidth || sourceEl.width) || 0,
      h0: Number(sourceEl.naturalHeight || sourceEl.videoHeight || sourceEl.height) || 0,
    };
  }

  function hasDecodedCanvasPixels(sourceEl) {
    const { w0, h0 } = resolveSourceDimensions(sourceEl, 0, 0);
    if (!w0 || !h0) return false;
    const probeW = Math.min(32, Math.max(4, w0));
    const probeH = Math.min(32, Math.max(4, h0));
    const probeCanvas = createOffscreenCanvas(probeW, probeH);
    if (!probeCanvas) return true;
    const ctx = probeCanvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return true;
    try {
      ctx.drawImage(sourceEl, 0, 0, probeW, probeH);
      const data = ctx.getImageData(0, 0, probeW, probeH).data;
      for (let i = 3; i < data.length; i += 4) {
        if (data[i] > 0) return true;
      }
      return false;
    } catch (_err) {
      return false;
    }
  }

  function locateAllResistorBodies(sourceEl, srcW, srcH) {
    const { w0, h0 } = resolveSourceDimensions(sourceEl, srcW, srcH);
    if (!w0 || !h0) return [];

    const workMax = 420;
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
    const { w0: srcW, h0: srcH } = resolveSourceDimensions(sourceEl, 0, 0);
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
    const res = analyzeHorizontalStripImageData(rgba, targetW, targetH, centerPct, {
      forcedBodyType: options.forcedBodyType,
    });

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
   * Computes a majority-vote resistor decoding across multiple detected resistor entries
   * (e.g. an aligned row or E24-bucketed group) so isolated specular-highlight outliers
   * do not corrupt the group's color bands or nominal E24 resistance value.
   */
  function majorityVoteResistors(entries, explicitLocale = null) {
    const locale = resolveLocale(explicitLocale);
    const valid = Array.isArray(entries) ? entries.filter((e) => e && typeof e === "object") : [];
    if (!valid.length) {
      return calculateFromBands(["yellow", "violet", "red", "gold"], 4, "carbon", locale);
    }

    let count5 = 0;
    let countMetal = 0;
    for (const e of valid) {
      if (Number(e.bandMode) === 5) count5++;
      if (e.bodyType === "metal") countMetal++;
    }
    const bandMode = count5 > valid.length / 2 ? 5 : 4;
    const bodyType = countMetal > valid.length / 2 ? "metal" : (bandMode === 5 ? "metal" : "carbon");

    // 1) E24-snapped ohms majority vote across individual entries
    const e24Buckets = new Map();
    for (const e of valid) {
      const rawOhms = Number(e.ohms) || parseResistanceString(e.value) || 0;
      const e24Ohms = rawOhms > 0 ? findNearestESeries(rawOhms, 4).nearestOhms : 0;
      const key = String(e24Ohms);
      if (!e24Buckets.has(key)) {
        e24Buckets.set(key, { e24Ohms, members: [] });
      }
      e24Buckets.get(key).members.push(e);
    }

    let dominantBucket = null;
    for (const bucket of e24Buckets.values()) {
      if (!dominantBucket || bucket.members.length > dominantBucket.members.length) {
        dominantBucket = bucket;
      }
    }

    // 2) Per-slot majority vote over bands (preferring members matching dominant E24 when >=2 agree)
    const votePool =
      dominantBucket && dominantBucket.members.length >= 2 ? dominantBucket.members : valid;
    const votedBands = [];
    for (let slot = 0; slot < bandMode; slot++) {
      const counts = new Map();
      for (const m of votePool) {
        const bArr = Array.isArray(m.bands) ? m.bands : [];
        const colorKey = bArr[slot];
        if (colorKey && isColorValidForSlot(colorKey, bandMode, slot)) {
          counts.set(colorKey, (counts.get(colorKey) || 0) + 1);
        }
      }
      let bestColor = null;
      let bestCnt = -1;
      for (const [k, cnt] of counts.entries()) {
        if (cnt > bestCnt) {
          bestCnt = cnt;
          bestColor = k;
        }
      }
      votedBands.push(bestColor);
    }

    let finalBands = sanitizeBands(votedBands, bandMode, bodyType);
    let calc = calculateFromBands(finalBands, bandMode, bodyType, locale);

    // Ensure 4-band majority result snaps cleanly to dominant E24 value if slot-wise vote landed off-grid
    if (bandMode === 4 && calc.ohms > 0 && !calc.eSeries.exact) {
      const targetE24 =
        dominantBucket && dominantBucket.e24Ohms > 0
          ? dominantBucket.e24Ohms
          : calc.eSeries.nearestOhms;
      if (targetE24 > 0) {
        finalBands = encodeOhmsToBands(targetE24, 4, finalBands);
        calc = calculateFromBands(finalBands, bandMode, bodyType, locale);
      }
    }

    return calc;
  }

  /**
   * Determines the unified body type ("carbon" -> 4 bands vs. "metal" -> 5 bands)
   * across a parallel row/group of resistors via Majority Vote so isolated reflections
   * on single resistors never flip individual boxes to 5-band Metal Film (or vice versa).
   */
  function resolveRowBodyMajority(entries) {
    const valid = Array.isArray(entries) ? entries.filter((e) => e && typeof e === "object") : [];
    if (valid.length < 2) return null;

    let metalModeVotes = 0;
    let bluePixelVotes = 0;
    let hasPixelSignal = false;

    for (const e of valid) {
      const hasExplicitPixel =
        typeof e.pixelIsBlue === "boolean" || typeof e.isBlueBody === "boolean";
      if (hasExplicitPixel) {
        hasPixelSignal = true;
        if (e.pixelIsBlue === true || e.isBlueBody === true) {
          bluePixelVotes++;
        }
      }
      if (e.bodyType === "metal" || Number(e.bandMode) === 5) {
        metalModeVotes++;
      }
    }

    let isMetal = false;
    if (hasPixelSignal && bluePixelVotes !== valid.length / 2) {
      // Physical body color across the row clearly separates Beige (Carbon) from Blue (Metal)
      isMetal = bluePixelVotes > valid.length / 2;
    } else if (metalModeVotes !== valid.length / 2) {
      isMetal = metalModeVotes > valid.length / 2;
    } else if (hasPixelSignal) {
      isMetal = bluePixelVotes > valid.length / 2;
    }

    return {
      bodyType: isMetal ? "metal" : "carbon",
      bandMode: isMetal ? 5 : 4,
    };
  }

  function convertBandsToRowBodyMode(candBands, candOhms, targetMode, targetBody, refBands, locale) {
    const src = Array.isArray(candBands) ? candBands.slice() : [];
    if (targetMode === 4) {
      let chosen4 = null;
      if (src.length >= 5) {
        const five = src.slice(0, 5);
        let bestScore = -1;
        for (let dropIdx = 0; dropIdx < 5; dropIdx++) {
          const sub4 = five.filter((_, k) => k !== dropIdx);
          let score = 0;
          if (Array.isArray(refBands) && refBands.length >= 4) {
            for (let s = 0; s < 4; s++) {
              if (sub4[s] === refBands[s]) score += 10;
            }
          }
          for (let s = 0; s < 4; s++) {
            if (isColorValidForSlot(sub4[s], 4, s)) score += 2;
          }
          if (sub4[3] === "gold" || sub4[3] === "silver") score += 3;
          const d0 = COLOR_BY_KEY[sub4[0]]?.digit;
          const d1 = COLOR_BY_KEY[sub4[1]]?.digit;
          if (typeof d0 === "number" && typeof d1 === "number" && E24_MANTISSAS.has(d0 * 10 + d1)) {
            score += 2;
          }
          if (score > bestScore) {
            bestScore = score;
            chosen4 = sub4;
          }
        }
      }
      const clean4 = sanitizeBands(
        chosen4 || (src.length >= 3 ? src : encodeOhmsToBands(candOhms || 4700, 4)),
        4,
        "carbon"
      ).slice(0, 4);
      const calc4 = calculateFromBands(clean4, 4, "carbon", locale);
      return {
        bandMode: 4,
        bodyType: "carbon",
        bands: clean4,
        ohms: calc4.ohms,
        e24Ohms: calc4.ohms > 0 ? findNearestESeries(calc4.ohms, 4).nearestOhms : 0,
        tolerance: calc4.tolerance,
        value: calc4.formattedValue,
        name: calc4.componentName,
        description: calc4.description,
      };
    }

    // targetMode === 5 ("metal")
    let chosen5 = null;
    if (Array.isArray(refBands) && refBands.length >= 5 && src.length >= 3) {
      // Check if 4-band outlier matches >= 3 ordered slots of the 5-band row consensus
      let rPtr = 0;
      let orderedMatches = 0;
      for (let s = 0; s < Math.min(4, src.length); s++) {
        while (rPtr < 5 && refBands[rPtr] !== src[s]) rPtr++;
        if (rPtr < 5 && refBands[rPtr] === src[s]) {
          orderedMatches++;
          rPtr++;
        }
      }
      if (orderedMatches >= 3) {
        chosen5 = refBands.slice(0, 5);
      }
    }
    const clean5 = sanitizeBands(
      chosen5 || encodeOhmsToBands(candOhms || 10000, 5, src),
      5,
      "metal"
    ).slice(0, 5);
    const calc5 = calculateFromBands(clean5, 5, "metal", locale);
    return {
      bandMode: 5,
      bodyType: "metal",
      bands: clean5,
      ohms: calc5.ohms,
      e24Ohms: calc5.ohms > 0 ? findNearestESeries(calc5.ohms, 4).nearestOhms : 0,
      tolerance: calc5.tolerance,
      value: calc5.formattedValue,
      name: calc5.componentName,
      description: calc5.description,
    };
  }

  /**
   * Groups pre-scanned individual axial resistor detections by identical / E24-rounded
   * resistance value (with row-level body-color & outlier absorption via Majority Vote).
   * Default output has 1 group per value (`boxes: [...]`, `quantity = boxes.length`).
   */
  function groupPreScannedResistors(rawDetections, explicitLocale = null) {
    const locale = resolveLocale(explicitLocale);
    const list = Array.isArray(rawDetections)
      ? rawDetections.filter((d) => d && typeof d === "object")
      : [];
    if (!list.length) return [];

    const normalized = list.map((d) => {
      const mode = Number(d.bandMode) === 5 ? 5 : 4;
      const body = d.bodyType === "metal" ? "metal" : (mode === 5 ? "metal" : "carbon");
      const rawOhms =
        Number(d.ohms) > 0
          ? Number(d.ohms)
          : parseResistanceString(d.value) ||
            (Array.isArray(d.bands) && d.bands.length >= 3
              ? calculateFromBands(d.bands, mode, body, locale).ohms
              : 0);
      const e24Ohms = rawOhms > 0 ? findNearestESeries(rawOhms, 4).nearestOhms : 0;
      const bands = Array.isArray(d.bands) && d.bands.length >= 3
        ? sanitizeBands(d.bands, mode, body).slice(0, mode)
        : encodeOhmsToBands(e24Ohms || 4700, mode).slice(0, mode);
      return {
        ...d,
        bandMode: mode,
        bodyType: body,
        bands,
        ohms: rawOhms,
        e24Ohms,
      };
    });

    // Step 1: Row-level Majority Vote for aligned parallel resistor strips
    // (1a: unify Beige Carbon [4 bands] vs. Blue Metal [5 bands]; 1b: absorb 1-band glare outliers)
    if (normalized.length >= 2) {
      const rowClusters = [];
      for (let i = 0; i < normalized.length; i++) {
        const item = normalized[i];
        const cy = ((Number(item.ymin) || 0) + (Number(item.ymax) || 0)) / 2;
        const cx = ((Number(item.xmin) || 0) + (Number(item.xmax) || 0)) / 2;
        const isVert = Boolean(item.vertical);
        let placed = false;
        for (const rc of rowClusters) {
          if (rc.vertical !== isVert) continue;
          const aligned = isVert ? Math.abs(cy - rc.avgCy) <= 0.14 : Math.abs(cx - rc.avgCx) <= 0.14;
          if (aligned) {
            rc.indices.push(i);
            rc.avgCy = (rc.avgCy * (rc.indices.length - 1) + cy) / rc.indices.length;
            rc.avgCx = (rc.avgCx * (rc.indices.length - 1) + cx) / rc.indices.length;
            placed = true;
            break;
          }
        }
        if (!placed) {
          rowClusters.push({
            vertical: isVert,
            avgCy: cy,
            avgCx: cx,
            indices: [i],
          });
        }
      }

      for (const rc of rowClusters) {
        if (rc.indices.length < 2) continue;
        const members = rc.indices.map((idx) => normalized[idx]);
        const rowBodyMaj = resolveRowBodyMajority(members);

        if (rowBodyMaj) {
          const matchingModeMembers = members.filter(
            (m) => m.bandMode === rowBodyMaj.bandMode && m.bodyType === rowBodyMaj.bodyType
          );
          const refCalc = matchingModeMembers.length
            ? majorityVoteResistors(matchingModeMembers, locale)
            : null;
          const refBands = refCalc ? refCalc.bands.slice(0, rowBodyMaj.bandMode) : null;

          for (const idx of rc.indices) {
            const cand = normalized[idx];
            if (cand.bandMode !== rowBodyMaj.bandMode || cand.bodyType !== rowBodyMaj.bodyType) {
              const converted = convertBandsToRowBodyMode(
                cand.bands,
                cand.ohms,
                rowBodyMaj.bandMode,
                rowBodyMaj.bodyType,
                refBands,
                locale
              );
              cand.bandMode = converted.bandMode;
              cand.bodyType = converted.bodyType;
              cand.bands = converted.bands;
              cand.ohms = converted.ohms;
              cand.e24Ohms = converted.e24Ohms;
              cand.tolerance = converted.tolerance;
              cand.value = converted.value;
            }
          }
        }

        if (rc.indices.length < 3) continue;
        const unifiedMembers = rc.indices.map((idx) => normalized[idx]);
        const e24Counts = new Map();
        for (const m of unifiedMembers) {
          e24Counts.set(m.e24Ohms, (e24Counts.get(m.e24Ohms) || 0) + 1);
        }
        let topE24 = 0;
        let topCnt = 0;
        for (const [val, cnt] of e24Counts.entries()) {
          if (cnt > topCnt) {
            topCnt = cnt;
            topE24 = val;
          }
        }
        // If >=55% of an aligned row share the same E24 value, absorb single-band glare outliers in that row
        if (topE24 > 0 && topCnt >= 2 && topCnt / unifiedMembers.length >= 0.55) {
          const majCalc = majorityVoteResistors(
            unifiedMembers.filter((m) => m.e24Ohms === topE24),
            locale
          );
          const majBands = majCalc.bands.slice(0, majCalc.bandMode);
          for (const idx of rc.indices) {
            const cand = normalized[idx];
            if (cand.e24Ohms === topE24 && cand.bandMode === majCalc.bandMode) continue;
            if (cand.bandMode === majCalc.bandMode) {
              let matchingBands = 0;
              for (let s = 0; s < majBands.length; s++) {
                if (cand.bands[s] === majBands[s]) matchingBands++;
              }
              if (matchingBands >= majBands.length - 1) {
                cand.bands = majBands.slice();
                cand.ohms = majCalc.ohms;
                cand.e24Ohms = topE24;
                cand.value = majCalc.formattedValue;
              }
            }
          }
        }
      }
    }

    // Step 2: Group by identical E24-rounded resistance value & bodyMode, preserving first-seen order
    const groupsByKey = new Map();
    for (const item of normalized) {
      const groupKey = `${item.bandMode}:${item.e24Ohms || item.ohms || 0}`;
      if (!groupsByKey.has(groupKey)) {
        groupsByKey.set(groupKey, []);
      }
      groupsByKey.get(groupKey).push(item);
    }

    const groupedOut = [];
    for (const members of groupsByKey.values()) {
      const voted = majorityVoteResistors(members, locale);
      const boxes = members.map((m) => ({
        xmin: m.xmin,
        ymin: m.ymin,
        xmax: m.xmax,
        ymax: m.ymax,
        vertical: Boolean(m.vertical),
        bandMode: voted.bandMode,
        bodyType: voted.bodyType,
        bands: sanitizeBands(m.bands, voted.bandMode, voted.bodyType).slice(0, voted.bandMode),
        ohms: m.ohms,
        value: m.value,
      }));
      const first = boxes[0];
      groupedOut.push({
        xmin: first.xmin,
        ymin: first.ymin,
        xmax: first.xmax,
        ymax: first.ymax,
        vertical: first.vertical,
        quantity: boxes.length,
        boxes,
        bandMode: voted.bandMode,
        bodyType: voted.bodyType,
        bands: voted.bands.slice(0, voted.bandMode),
        ohms: voted.ohms,
        e24Ohms: findNearestESeries(voted.ohms, 4).nearestOhms,
        tolerance: voted.tolerance,
        value: voted.formattedValue,
        name: voted.componentName,
        description: voted.description,
        categoryPath: ["Electronics", "Resistors"],
        package: "Axial",
        footprint: DEFAULT_AXIAL_FOOTPRINT,
        componentClass: "resistor",
      });
    }

    return groupedOut;
  }

  /**
   * Stage 0 + Stage 3 Pre-Scan on full uploaded/captured image.
   * By default (`options.groupByValue !== false`), groups detected resistors by identical / E24-snapped
   * resistance value using Majority Vote across individual boxes (`boxes: [...]`, `quantity = boxes.length`).
   */
  function preScanImageElement(sourceEl, explicitLocale = null, options = {}) {
    const { w0: srcW, h0: srcH } = resolveSourceDimensions(sourceEl, 0, 0);
    if (!srcW || !srcH) return [];

    const clusters = locateAllResistorBodies(sourceEl, srcW, srcH);
    if (!clusters.length) return [];

    const locale = resolveLocale(explicitLocale);
    const stagedEntries = [];
    const round4 = (v) => Math.round(v * 10000) / 10000;

    for (let cIdx = 0; cIdx < clusters.length; cIdx++) {
      const cluster = clusters[cIdx];
      const bw = Math.max(8, cluster.x2 - cluster.x1);
      const bh = Math.max(8, cluster.y2 - cluster.y1);
      const bodyNorm = {
        x: cluster.x1 / srcW,
        y: cluster.y1 / srcH,
        w: bw / srcW,
        h: bh / srcH,
      };

      let scan = scanResistorBoxCrop(sourceEl, bodyNorm, {
        vertical: cluster.vertical,
        refineBody: false,
        locale,
      });

      // Off-center latitude fallback if central cylinder line hit specular glare
      if (!scan.detected) {
        for (const altCenter of [0.32, 0.68]) {
          const altScan = scanResistorBoxCrop(sourceEl, bodyNorm, {
            vertical: cluster.vertical,
            refineBody: false,
            centerPct: altCenter,
            locale,
          });
          if (altScan.detected) {
            scan = altScan;
            break;
          }
        }
      }

      // Slight axial lead padding along longitudinal axis so the UI box frames the resistor cleanly
      const padAlongX = cluster.vertical ? bw * 0.08 : bw * 0.14;
      const padAlongY = cluster.vertical ? bh * 0.14 : bh * 0.08;
      const xmin = Math.max(0, Math.min(1, (cluster.x1 - padAlongX) / srcW));
      const ymin = Math.max(0, Math.min(1, (cluster.y1 - padAlongY) / srcH));
      const xmax = Math.max(xmin + 0.015, Math.min(1, (cluster.x2 + padAlongX) / srcW));
      const ymax = Math.max(ymin + 0.015, Math.min(1, (cluster.y2 + padAlongY) / srcH));

      stagedEntries.push({
        order: cIdx,
        cluster,
        bodyNorm,
        scan,
        xmin: round4(xmin),
        ymin: round4(ymin),
        xmax: round4(xmax),
        ymax: round4(ymax),
      });
    }

    // Group parallel aligned entries into rows (using cluster.rowId when >= 0, or spatial alignment fallback)
    const rowBuckets = new Map();
    let fallbackRowSeq = 10000;
    const spatialRows = [];
    for (const entry of stagedEntries) {
      let rId = typeof entry.cluster.rowId === "number" ? entry.cluster.rowId : -1;
      if (rId < 0) {
        const cy = (entry.ymin + entry.ymax) / 2;
        const cx = (entry.xmin + entry.xmax) / 2;
        const isVert = Boolean(entry.cluster.vertical);
        let matched = null;
        for (const sr of spatialRows) {
          if (sr.vertical !== isVert) continue;
          const aligned = isVert ? Math.abs(cy - sr.avgCy) <= 0.14 : Math.abs(cx - sr.avgCx) <= 0.14;
          if (aligned) {
            matched = sr;
            sr.count++;
            sr.avgCy = (sr.avgCy * (sr.count - 1) + cy) / sr.count;
            sr.avgCx = (sr.avgCx * (sr.count - 1) + cx) / sr.count;
            break;
          }
        }
        if (!matched) {
          matched = {
            rowId: fallbackRowSeq++,
            vertical: isVert,
            avgCy: cy,
            avgCx: cx,
            count: 1,
          };
          spatialRows.push(matched);
        }
        rId = matched.rowId;
      }
      entry.effectiveRowId = rId;
      if (!rowBuckets.has(rId)) rowBuckets.set(rId, []);
      rowBuckets.get(rId).push(entry);
    }

    // Row-level Majority Vote for body color & band count: Beige (Carbon, 4 bands) vs. Blue (Metal, 5 bands).
    // Re-scans any reflection-skewed box in the row with forcedBodyType so every box uses the row's body type.
    const rowBodyMajorityMap = new Map();
    for (const [rId, rowEntries] of rowBuckets.entries()) {
      if (rowEntries.length < 2) continue;
      const primaryEntries = rowEntries.filter((e) => !e.cluster.fromPitchGrid && e.scan.detected);
      const votePool = primaryEntries.length >= 2 ? primaryEntries : rowEntries;
      const voteInputs = votePool.map((e) => ({
        pixelIsBlue:
          typeof e.cluster.isBlue === "boolean"
            ? Boolean(e.cluster.isBlue || (e.scan.detected && e.scan.isBlueBody))
            : undefined,
        isBlueBody: e.scan.detected ? Boolean(e.scan.isBlueBody) : undefined,
        bodyType: e.scan.detected ? e.scan.bodyType : e.cluster.isBlue ? "metal" : "carbon",
        bandMode: e.scan.detected ? e.scan.bandMode : e.cluster.isBlue ? 5 : 4,
      }));
      const rowMaj = resolveRowBodyMajority(voteInputs);
      if (!rowMaj) continue;
      rowBodyMajorityMap.set(rId, rowMaj);

      for (const entry of rowEntries) {
        if (
          !entry.scan.detected ||
          entry.scan.bodyType !== rowMaj.bodyType ||
          entry.scan.bandMode !== rowMaj.bandMode
        ) {
          let rescan = scanResistorBoxCrop(sourceEl, entry.bodyNorm, {
            vertical: entry.cluster.vertical,
            refineBody: false,
            forcedBodyType: rowMaj.bodyType,
            locale,
          });
          if (!rescan.detected) {
            for (const altCenter of [0.32, 0.68]) {
              const altRescan = scanResistorBoxCrop(sourceEl, entry.bodyNorm, {
                vertical: entry.cluster.vertical,
                refineBody: false,
                centerPct: altCenter,
                forcedBodyType: rowMaj.bodyType,
                locale,
              });
              if (altRescan.detected) {
                rescan = altRescan;
                break;
              }
            }
          }
          if (rescan.detected || (rowMaj.bodyType === "metal" && (entry.scan.segmentCount || 0) < 4)) {
            entry.scan = rescan;
          }
        }
      }
    }

    // Build row consensus from primary (!fromPitchGrid) resistors in aligned parallel tape strips
    // so glare-washed members recovered via Pitch-Interpolation inherit homogeneous strip consensus
    const decodedByRow = new Map();
    for (const entry of stagedEntries) {
      const rId = entry.effectiveRowId;
      if (rId >= 0 && entry.scan.detected && !entry.cluster.fromPitchGrid) {
        if (!decodedByRow.has(rId)) decodedByRow.set(rId, []);
        decodedByRow.get(rId).push({
          bandMode: entry.scan.bandMode,
          bodyType: entry.scan.bodyType,
          bands: entry.scan.bands,
          ohms: entry.scan.ohms,
          value: entry.scan.formattedValue,
        });
      }
    }

    const rowConsensus = new Map();
    for (const [rId, members] of decodedByRow.entries()) {
      if (members.length >= 3) {
        const e24Freq = new Map();
        let topCnt = 0;
        for (const m of members) {
          if (!isPlausiblePreScanE24(m.ohms || 0, m.bandMode, m.bodyType === "metal")) continue;
          const e24 = findNearestESeries(m.ohms || 0, 4).nearestOhms;
          const nextCnt = (e24Freq.get(e24) || 0) + 1;
          e24Freq.set(e24, nextCnt);
          if (nextCnt > topCnt) topCnt = nextCnt;
        }
        if (topCnt / members.length >= 0.6) {
          rowConsensus.set(rId, majorityVoteResistors(members, locale));
        }
      }
    }

    let validE24Candidates = 0;
    const rawDetections = [];
    for (const entry of stagedEntries) {
      const rId = entry.effectiveRowId;
      const rowMaj = rowBodyMajorityMap.get(rId) || null;
      const consensus = rId >= 0 && rowConsensus.has(rId) ? rowConsensus.get(rId) : null;
      let localized = null;
      let usedConsensus = false;
      if (entry.cluster.fromPitchGrid && consensus) {
        localized = consensus;
        usedConsensus = true;
      } else if (entry.scan.detected) {
        const targetMode = rowMaj ? rowMaj.bandMode : entry.scan.bandMode;
        const targetBody = rowMaj ? rowMaj.bodyType : entry.scan.bodyType;
        if (entry.scan.bandMode !== targetMode || entry.scan.bodyType !== targetBody) {
          const converted = convertBandsToRowBodyMode(
            entry.scan.bands,
            entry.scan.ohms,
            targetMode,
            targetBody,
            consensus ? consensus.bands : null,
            locale
          );
          localized = calculateFromBands(converted.bands, targetMode, targetBody, locale);
        } else {
          localized = calculateFromBands(
            entry.scan.bands,
            targetMode,
            targetBody,
            locale
          );
        }
      } else if (consensus) {
        localized = consensus;
        usedConsensus = true;
      }
      if (!localized) continue;

      const isBlueCand = Boolean(
        localized.bodyType === "metal" &&
          (entry.cluster.isBlue || (entry.scan.detected && entry.scan.isBlueBody))
      );
      if (usedConsensus || isPlausiblePreScanE24(localized.ohms, localized.bandMode, isBlueCand)) {
        validE24Candidates++;
      }

      rawDetections.push({
        xmin: entry.xmin,
        ymin: entry.ymin,
        xmax: entry.xmax,
        ymax: entry.ymax,
        vertical: Boolean(entry.cluster.vertical),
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

    // As soon as >= 1 genuine resistor component (past PCB/pin-header guards) is detected,
    // open it directly in the Inspector so the user decides instead of forcing an LLM call.
    if (!rawDetections.length) {
      return [];
    }

    if (options && options.groupByValue === false) {
      return rawDetections;
    }
    return groupPreScannedResistors(rawDetections, locale);
  }

  return {
    IEC_COLORS,
    COLOR_BY_KEY,
    DEFAULT_AXIAL_FOOTPRINT,
    rgbToHsv,
    rgbToLab,
    isSpecularHighlight,
    normalizeRingAgainstBody,
    rankBandColors,
    classifyHsvBand,
    formatOhms,
    formatAsciiOhms,
    formatMultiplier,
    parseResistanceString,
    getSlotType,
    isColorValidForSlot,
    sanitizeBands,
    findNearestESeries,
    isValidE24Ohms,
    isPlausiblePreScanE24,
    encodeOhmsToBands,
    flipBands,
    calculateFromBands,
    analyzeHorizontalStripImageData,
    hasDecodedCanvasPixels,
    locateResistorBodiesInRgba,
    locateAllResistorBodies,
    scanResistorBoxCrop,
    resolveRowBodyMajority,
    majorityVoteResistors,
    groupPreScannedResistors,
    preScanImageElement,
  };
});
