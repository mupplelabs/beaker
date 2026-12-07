/* =========================================================================
   Bidirectional 4-/5-Band Resistor Color-Code & E-Series Calculator
   Ported & adapted from mupplelabs/PartLens as an offline Alpine.js tool
   ========================================================================= */

const IEC_RESISTOR_COLORS = [
  { key: "black", digit: 0, mult: 1, tol: null, hex: "#18181b" },
  { key: "brown", digit: 1, mult: 10, tol: "±1%", hex: "#7c3f1c" },
  { key: "red", digit: 2, mult: 100, tol: "±2%", hex: "#dc2626" },
  { key: "orange", digit: 3, mult: 1e3, tol: null, hex: "#ea580c" },
  { key: "yellow", digit: 4, mult: 1e4, tol: null, hex: "#facc15" },
  { key: "green", digit: 5, mult: 1e5, tol: "±0.5%", hex: "#16a34a" },
  { key: "blue", digit: 6, mult: 1e6, tol: "±0.25%", hex: "#2563eb" },
  { key: "violet", digit: 7, mult: 1e7, tol: "±0.1%", hex: "#9333ea" },
  { key: "grey", digit: 8, mult: 1e8, tol: "±0.05%", hex: "#64748b" },
  { key: "white", digit: 9, mult: 1e9, tol: null, hex: "#f8fafc" },
  { key: "gold", digit: null, mult: 0.1, tol: "±5%", hex: "#ca8a04" },
  { key: "silver", digit: null, mult: 0.01, tol: "±10%", hex: "#94a3b8" },
];

const COLOR_MAP = Object.fromEntries(IEC_RESISTOR_COLORS.map((c) => [c.key, c]));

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

const EIA96_MULT = {
  Z: 0.001, Y: 0.01, R: 0.01, X: 0.1, S: 0.1,
  A: 1, B: 10, H: 10, C: 100, D: 1000, E: 10000, F: 100000,
};

function formatResistance(ohms) {
  if (!Number.isFinite(ohms) || ohms < 0) return "0 Ω";
  if (ohms >= 1e9) return `${+(ohms / 1e9).toFixed(2)} GΩ`;
  if (ohms >= 1e6) return `${+(ohms / 1e6).toFixed(2)} MΩ`;
  if (ohms >= 1e3) return `${+(ohms / 1e3).toFixed(2)} kΩ`;
  if (ohms < 10) return `${+ohms.toFixed(2)} Ω`;
  return `${+ohms.toFixed(1)} Ω`;
}

function parseResistanceInput(raw) {
  if (!raw) return null;
  let s = String(raw).trim().replace(",", ".").replace(/ohm|Ω/gi, "").trim();
  if (!s) return null;

  // R-notation: 4k7, 4R7, R22, 2M2
  const rMatch = s.match(/^(\d*)([rRkKmMgG])(\d+)$/);
  if (rMatch) {
    const whole = rMatch[1] ? parseInt(rMatch[1], 10) : 0;
    const frac = parseFloat(`0.${rMatch[3]}`);
    const unit = rMatch[2].toLowerCase();
    const scale = unit === "g" ? 1e9 : unit === "m" ? 1e6 : unit === "k" ? 1e3 : 1;
    return (whole + frac) * scale;
  }

  const suffixMatch = s.match(/^(\d+(?:\.\d+)?)\s*([rRkKmMgG])?$/);
  if (suffixMatch) {
    const val = parseFloat(suffixMatch[1]);
    const unit = (suffixMatch[2] || "r").toLowerCase();
    const scale = unit === "g" ? 1e9 : unit === "m" ? 1e6 : unit === "k" ? 1e3 : 1;
    return val * scale;
  }
  return null;
}

function findNearestESeries(ohms, mode) {
  if (!ohms || ohms <= 0) {
    return { exact: true, series: mode === 5 ? "E96" : "E24", nearestOhms: 0 };
  }
  const seriesName = mode === 5 ? "E96" : "E24";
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
    series: seriesName,
    nearestOhms: bestVal,
  };
}

document.addEventListener("alpine:init", () => {
  Alpine.data("resistorCalculator", () => ({
    bandMode: 4,
    bodyType: "carbon",
    activeSlot: 0,
    bands: ["yellow", "violet", "red", "gold", "brown"],
    resistanceInput: "4.7k",
    smdInput: "",
    smdResult: "",
    colors: IEC_RESISTOR_COLORS,

    get activeBandCount() {
      return this.bandMode;
    },

    slotType(idx) {
      if (this.bandMode === 5) {
        if (idx <= 2) return "digit";
        if (idx === 3) return "mult";
        return "tol";
      }
      if (idx <= 1) return "digit";
      if (idx === 2) return "mult";
      return "tol";
    },

    slotLabel(idx) {
      if (this.bandMode === 5) {
        const keys = [
          "resistor.band_1",
          "resistor.band_2",
          "resistor.band_3_digit",
          "resistor.band_mult",
          "resistor.band_tol",
        ];
        return window.beakerT(keys[idx]);
      }
      const keys = [
        "resistor.band_1",
        "resistor.band_2",
        "resistor.band_mult",
        "resistor.band_tol",
      ];
      return window.beakerT(keys[idx]);
    },

    colorName(key) {
      return window.beakerT(`resistor.colors.${key}`);
    },

    colorHex(key) {
      return (COLOR_MAP[key] || COLOR_MAP.brown).hex;
    },

    slotDisplayValue(idx) {
      const c = COLOR_MAP[this.bands[idx]] || COLOR_MAP.brown;
      const st = this.slotType(idx);
      if (st === "digit") return String(c.digit ?? 0);
      if (st === "mult") {
        const m = c.mult ?? 1;
        if (m >= 1e9) return "×1G";
        if (m >= 1e6) return `×${m / 1e6}M`;
        if (m >= 1e3) return `×${m / 1e3}k`;
        return `×${m}`;
      }
      return c.tol || "±5%";
    },

    isColorValidForActiveSlot(colorObj) {
      const st = this.slotType(this.activeSlot);
      if (st === "digit") {
        if (this.activeSlot === 0 && colorObj.key === "black") return false;
        return colorObj.digit !== null;
      }
      if (st === "mult") return colorObj.mult !== null;
      return colorObj.tol !== null;
    },

    get calculatedOhms() {
      if (this.bandMode === 5) {
        const d0 = COLOR_MAP[this.bands[0]]?.digit ?? 4;
        const d1 = COLOR_MAP[this.bands[1]]?.digit ?? 7;
        const d2 = COLOR_MAP[this.bands[2]]?.digit ?? 0;
        const mult = COLOR_MAP[this.bands[3]]?.mult ?? 10;
        return (d0 * 100 + d1 * 10 + d2) * mult;
      }
      const d0 = COLOR_MAP[this.bands[0]]?.digit ?? 4;
      const d1 = COLOR_MAP[this.bands[1]]?.digit ?? 7;
      const mult = COLOR_MAP[this.bands[2]]?.mult ?? 100;
      return (d0 * 10 + d1) * mult;
    },

    get toleranceText() {
      const tolIdx = this.bandMode === 5 ? 4 : 3;
      return COLOR_MAP[this.bands[tolIdx]]?.tol || (this.bandMode === 5 ? "±1%" : "±5%");
    },

    get formattedResult() {
      return `${formatResistance(this.calculatedOhms)} ${this.toleranceText}`;
    },

    get eSeriesInfo() {
      return findNearestESeries(this.calculatedOhms, this.bandMode);
    },

    get eSeriesMessage() {
      const info = this.eSeriesInfo;
      if (info.exact) {
        return window.beakerT("resistor.e_series_exact", { series: info.series });
      }
      return window.beakerT("resistor.e_series_nearest", {
        series: info.series,
        nearest: formatResistance(info.nearestOhms),
      });
    },

    setMode(mode) {
      const currentOhms = this.calculatedOhms;
      this.bandMode = mode;
      this.bodyType = mode === 5 ? "metal" : "carbon";
      if (this.activeSlot >= mode) {
        this.activeSlot = mode - 1;
      }
      this.encodeOhmsToBands(currentOhms);
    },

    pickSwatch(colorKey) {
      this.bands[this.activeSlot] = colorKey;
      this.resistanceInput = formatResistance(this.calculatedOhms).replace(" Ω", "").replace(" ", "");
      this.activeSlot = (this.activeSlot + 1) % this.bandMode;
    },

    reverseDirection() {
      if (this.bandMode === 5) {
        const [b0, b1, b2, b3] = this.bands;
        if (COLOR_MAP[b3]?.digit !== null && b3 !== "black") {
          this.bands[0] = b3;
          this.bands[1] = b2;
          this.bands[2] = b1;
          this.bands[3] = b0;
        }
      } else {
        const [b0, , b2] = this.bands;
        if (COLOR_MAP[b2]?.digit !== null && b2 !== "black") {
          this.bands[0] = b2;
          this.bands[2] = b0;
        }
      }
    },

    encodeFromText() {
      const parsed = parseResistanceInput(this.resistanceInput);
      if (parsed !== null && parsed > 0) {
        this.encodeOhmsToBands(parsed);
      }
    },

    snapToNearestE() {
      const info = this.eSeriesInfo;
      if (info.nearestOhms > 0) {
        this.encodeOhmsToBands(info.nearestOhms);
        this.resistanceInput = formatResistance(info.nearestOhms).replace(" Ω", "").replace(" ", "");
      }
    },

    encodeOhmsToBands(targetOhms) {
      if (!targetOhms || targetOhms <= 0) return;
      const sigDigits = this.bandMode === 5 ? 3 : 2;
      const minBase = sigDigits === 3 ? 100 : 10;
      const maxBase = sigDigits === 3 ? 999 : 99;

      let bestBands = null;
      let bestErr = Infinity;

      for (const multColor of IEC_RESISTOR_COLORS) {
        if (multColor.mult === null) continue;
        const rawBase = Math.round(targetOhms / multColor.mult);
        if (rawBase < minBase || rawBase > maxBase) continue;
        const reconstructed = rawBase * multColor.mult;
        const err = Math.abs(reconstructed - targetOhms);
        if (err < bestErr) {
          bestErr = err;
          const digits = String(rawBase)
            .split("")
            .map((d) => IEC_RESISTOR_COLORS.find((c) => c.digit === Number(d))?.key || "black");
          bestBands = [...digits, multColor.key];
        }
      }

      if (bestBands) {
        if (this.bandMode === 5) {
          const tol = COLOR_MAP[this.bands[4]]?.tol ? this.bands[4] : "brown";
          this.bands = [bestBands[0], bestBands[1], bestBands[2], bestBands[3], tol];
        } else {
          const tol = COLOR_MAP[this.bands[3]]?.tol ? this.bands[3] : "gold";
          this.bands = [bestBands[0], bestBands[1], bestBands[2], tol, "brown"];
        }
      }
    },

    decodeSmd() {
      const code = this.smdInput.trim().toUpperCase();
      if (!code) {
        this.smdResult = "";
        return;
      }
      if (code === "0" || code === "000" || code === "0000") {
        this.smdResult = "0 Ω";
        return;
      }
      if (/^\d*R\d+$/.test(code)) {
        const val = parseFloat(code.replace("R", "."));
        this.smdResult = formatResistance(val);
        this.encodeOhmsToBands(val);
        return;
      }
      if (/^\d{3,4}$/.test(code)) {
        const base = parseInt(code.slice(0, -1), 10);
        const exp = parseInt(code.slice(-1), 10);
        const ohms = base * Math.pow(10, exp);
        this.smdResult = formatResistance(ohms);
        this.encodeOhmsToBands(ohms);
        return;
      }
      const eia = code.match(/^(\d{2})([ZYRXSABHCDEF])$/);
      if (eia) {
        const idx = parseInt(eia[1], 10) - 1;
        if (idx >= 0 && idx < E96_BASE.length) {
          const ohms = E96_BASE[idx] * 100 * EIA96_MULT[eia[2]];
          this.smdResult = `${formatResistance(ohms)} ±1% (EIA-96)`;
          this.setMode(5);
          this.encodeOhmsToBands(ohms);
          return;
        }
      }
      this.smdResult = "—";
    },

    applyValueToForm() {
      const formatted = this.formattedResult;
      const inspectorWorkspace = document.querySelector(".capture-review-workspace");
      if (inspectorWorkspace) {
        window.dispatchEvent(
          new CustomEvent("beaker-apply-value", { detail: { value: formatted } })
        );
        window.dispatchEvent(new CustomEvent("beaker-close-drawers"));
        return;
      }
      const valField = document.getElementById("review-attr-value");
      const nameField = document.getElementById("review-item-name");
      if (valField) {
        valField.value = formatted;
        valField.dispatchEvent(new Event("input", { bubbles: true }));
        if (nameField && !nameField.value.trim()) {
          nameField.value = `Resistor ${formatted}`;
        }
        window.dispatchEvent(new CustomEvent("beaker-close-drawers"));
        setTimeout(() => valField.focus(), 60);
      } else {
        window.location.href = `/items/capture?prefill_value=${encodeURIComponent(formatted)}`;
      }
    },
  }));
});
