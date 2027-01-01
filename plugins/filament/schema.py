from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

MATERIALS = ("PLA", "PETG", "ASA", "ABS", "TPU", "PA", "PC")
DEFAULT_DIAMETER_MM = 1.75
QUICK_CONSUME_GRAMS = (10, 25, 50)
_DB_PATH = Path(__file__).parent / "data" / "filament_db.json"
_BAMBU_FILAMENTS_V2_PATH = Path(__file__).parent / "data" / "bambu_lab_filaments-v2_3.json"


class FilamentAttributes(BaseModel):
    material: str | None = Field(default=None, description="PLA, PETG, ASA, ABS, TPU, PA or PC")
    brand: str | None = None
    sub_brand: str | None = None
    material_label: str | None = None
    color_name: str | None = None
    color_hex: str | None = Field(default=None, description="#RRGGBB")
    diameter_mm: float = DEFAULT_DIAMETER_MM
    tare_weight_g: float | None = None
    gross_weight_g: float | None = None
    net_weight_g: float | None = None
    nominal_weight_g: float | None = None
    total_len_mm: float | None = None
    remain_pct: int | None = None
    temp_nozzle: str | None = None
    temp_bed: str | None = None
    nozzle_temp_min: int | None = None
    nozzle_temp_max: int | None = None
    bed_temp: int | None = None
    drying_temp: int | None = None
    drying_time: int | None = None
    tray_uuid: str | None = None
    tray_id_name: str | None = None
    ean: str | None = None
    rfid_uid: str | None = None
    catalog_id: str | None = None
    default_storage_location_id: int | None = None
    finish: str | None = None
    pattern: str | None = None
    translucent: bool | None = None
    glow: bool | None = None


# --------------------------------------------------------------------------- weight logic
def compute_net_weight(gross_g: float, tare_g: float) -> float:
    """Net filament weight = gross - tare (never below 0)."""
    gross = float(gross_g)
    tare = float(tare_g)
    if gross < 0 or tare < 0:
        raise ValueError("weights must be non-negative")
    return round(max(0.0, gross - tare), 1)


def apply_consumption(net_g: float, used_g: float) -> float:
    """Subtract consumed grams from the net weight, clamped at 0."""
    if used_g < 0:
        raise ValueError("used grams must be non-negative")
    return round(max(0.0, float(net_g) - float(used_g)), 1)


def normalize_material(raw: str | None) -> str | None:
    low = re.sub(r"[^a-z0-9]", "", (raw or "").lower())
    if not low:
        return None
    if low.startswith("petg") or low == "pet":
        return "PETG"
    if low.startswith(("pa", "nylon")) and not low.startswith("pla"):
        return "PA"
    for mat in ("PLA", "ASA", "ABS", "TPU", "TPE", "PC"):
        if low.startswith(mat.lower()):
            return "TPU" if mat == "TPE" else mat
    return None


def normalize_hex(raw: str | None) -> str | None:
    v = (raw or "").strip().lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{8}", v):  # RRGGBBAA
        v = v[:6]
    if re.fullmatch(r"[0-9a-fA-F]{3}", v):
        v = "".join(c * 2 for c in v)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return None
    return "#" + v.upper()


# --------------------------------------------------------------------------- Color & Bambu metadata helpers
_BAMBU_COLOR_HEX_MAP: dict[str, str] = {
    "#FFFFFF": "White",
    "#F4F4F4": "Ivory White",
    "#E8E8E8": "Ivory White",
    "#D9D9D9": "Light Gray",
    "#000000": "Schwarz",
    "#101010": "Schwarz",
    "#161616": "Schwarz",
    "#1B1B1B": "Schwarz",
    "#8E9089": "Gray",
    "#808080": "Gray",
    "#A6A9AA": "Silver",
    "#C0C0C0": "Silver",
    "#C12E1F": "Rot",
    "#DE4343": "Rot",
    "#FF0000": "Rot",
    "#D32F2F": "Rot",
    "#B71C1C": "Rot",
    "#00AE42": "Bambu Green",
    "#008000": "Green",
    "#3F8E43": "Green",
    "#61C680": "Green",
    "#0A2989": "Blue",
    "#0056B8": "Blue",
    "#0000FF": "Blue",
    "#1565C0": "Blue",
    "#0086D6": "Cyan",
    "#00B0F0": "Cyan",
    "#FF6A13": "Orange",
    "#FF5500": "Orange",
    "#F98C36": "Orange",
    "#F4EE2A": "Yellow",
    "#FFF144": "Yellow",
    "#FFD700": "Yellow",
    "#FFFF00": "Yellow",
    "#5E43B7": "Purple",
    "#800080": "Purple",
    "#9565C4": "Purple",
    "#E8AFCF": "Pink",
    "#F55A74": "Pink",
    "#FF69B4": "Pink",
    "#7D6556": "Brown",
    "#8D6E63": "Brown",
    "#6D4C41": "Brown",
    "#9D7856": "Brown",
    "#8B5A2B": "Brown",
    "#E4BD68": "Gold",
    "#D4AF37": "Gold",
    "#E8DBB7": "Beige",
    "#F5F5DC": "Beige",
}

_BASIC_COLOR_PALETTE: tuple[tuple[tuple[int, int, int], str], ...] = (
    ((255, 255, 255), "White"),
    ((0, 0, 0), "Schwarz"),
    ((128, 128, 128), "Gray"),
    ((220, 38, 38), "Rot"),
    ((22, 163, 74), "Green"),
    ((37, 99, 235), "Blue"),
    ((6, 182, 212), "Cyan"),
    ((234, 179, 8), "Yellow"),
    ((249, 115, 22), "Orange"),
    ((147, 51, 234), "Purple"),
    ((236, 72, 153), "Pink"),
    ((139, 90, 43), "Brown"),
    ((210, 180, 140), "Beige"),
)

_KNOWN_FILAMENT_VENDORS: tuple[str, ...] = (
    "Bambu Lab",
    "Bambu",
    "Prusament",
    "Polymaker",
    "SUNLU",
    "eSUN",
    "Overture",
    "Elegoo",
    "Creality",
    "Anycubic",
    "Hatchbox",
    "Eryone",
    "3DJake",
)


def resolve_color_name(
    color_hex: str | None,
    sub_brand: str | None = None,
    material: str | None = None,
) -> str:
    """Resolve a hex color to a human-readable color name (Bambu Lab table + RGB distance fallback)."""
    hx = normalize_hex(color_hex)
    if not hx:
        return ""
    ctx = f"{sub_brand or ''} {material or ''}".lower()
    if hx == "#FFFFFF" and "bambu" in ctx and "pla" in ctx and "matte" not in ctx:
        return "Jade-Weiß"
    if hx in _BAMBU_COLOR_HEX_MAP:
        return _BAMBU_COLOR_HEX_MAP[hx]

    r = int(hx[1:3], 16)
    g = int(hx[3:5], 16)
    b = int(hx[5:7], 16)
    best_name = "Gray"
    best_dist = float("inf")
    for (pr, pg, pb), name in _BASIC_COLOR_PALETTE:
        dist = (r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2
        if dist < best_dist:
            best_dist = dist
            best_name = name
    return best_name


@lru_cache
def load_bambu_filaments_v2() -> tuple[dict[str, Any], ...]:
    """Load and cache the Bambu Lab v2_3 filament catalog (with alt_hex support)."""
    try:
        raw = json.loads(_BAMBU_FILAMENTS_V2_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return ()
        entries: list[dict[str, Any]] = []
        for row in raw:
            if not isinstance(row, dict):
                continue
            hx = normalize_hex(str(row.get("color_hex") or ""))
            mat = str(row.get("material") or "").strip()
            if not hx or not mat:
                continue
            raw_alt = row.get("alt_hex") or []
            alt_hexes: list[str] = []
            if isinstance(raw_alt, list):
                for alt in raw_alt:
                    norm_alt = normalize_hex(str(alt or ""))
                    if norm_alt and norm_alt not in alt_hexes:
                        alt_hexes.append(norm_alt)
            entries.append(
                {
                    "brand": str(row.get("brand") or "Bambu Lab").strip(),
                    "material": mat,
                    "color_hex": hx,
                    "alt_hex": tuple(alt_hexes),
                    "name_en": str(row.get("name_en") or "").strip(),
                    "name_de": str(row.get("name_de") or "").strip(),
                }
            )
        return tuple(entries)
    except Exception:
        return ()


_GENERIC_COLOR_FALLBACK_NAMES: frozenset[str] = frozenset(
    {name.strip().lower() for _, name in _BASIC_COLOR_PALETTE}
    | {name.strip().lower() for name in _BAMBU_COLOR_HEX_MAP.values()}
)


def is_generic_color_fallback(color_name: str | None, color_hex: str | None = None) -> bool:
    """Return True if `color_name` is empty, a #RRGGBB hex string, or a generic palette fallback."""
    name = (color_name or "").strip()
    if not name:
        return True
    if normalize_hex(name):
        return True
    hx = normalize_hex(color_hex)
    if hx and name.upper() == hx:
        return True
    return name.lower() in _GENERIC_COLOR_FALLBACK_NAMES


def _strip_bambu_brand_prefix(value: str | None) -> str:
    s = (value or "").strip()
    for prefix in ("Bambu Lab ", "Bambu "):
        if s.lower().startswith(prefix.lower()):
            return s[len(prefix) :].strip()
    return s


def lookup_bambu_filament_color(
    *,
    material: str | None = None,
    sub_brand: str | None = None,
    color_hex: str | None = None,
    locale: str = "en",
) -> tuple[str, bool]:
    """Match (tray_type, tray_sub_brands, normalized_hex) against bambu_lab_filaments-v2_3.json.

    Checks both `color_hex` and `alt_hex` entries.
    Returns `(localized_name, True)` on an exact catalog match, or `(normalized_hex, False)` as fallback.
    """
    hx = normalize_hex(color_hex)
    if not hx:
        return "", False

    candidates: list[str] = []
    for raw_cand in (_strip_bambu_brand_prefix(sub_brand), (sub_brand or "").strip(), (material or "").strip()):
        low = raw_cand.lower()
        if low and low not in candidates:
            candidates.append(low)

    use_de = (locale or "en").strip().lower().startswith("de")
    catalog = load_bambu_filaments_v2()
    for cand in candidates:
        for entry in catalog:
            if entry["material"].lower() == cand and (
                entry["color_hex"] == hx or hx in entry.get("alt_hex", ())
            ):
                name = (entry["name_de"] if use_de else entry["name_en"]) or entry["name_en"] or hx
                return name, True

    return hx, False


def suggest_third_party_metadata(
    *,
    tray_info_idx: str | None = None,
    material: str | None = None,
    sub_brand: str | None = None,
    color_hex: str | None = None,
) -> dict[str, str]:
    """Optional suggestion for non-RFID spools in review/create dialogs using tray_info_idx + RGB distance."""
    idx = (tray_info_idx or "").strip().upper()
    mat = normalize_material(material) or (material or "").strip()
    sub = (sub_brand or "").strip()

    suggested_brand = ""
    suggested_label = sub
    if idx:
        from plugins.filament.bambu_profiles import resolve_tray_info

        cached = resolve_tray_info(idx)
        if cached:
            suggested_brand = cached.get("vendor") or ""
            if not suggested_label:
                suggested_label = cached.get("profile_name") or mat
        if not suggested_brand:
            if idx.startswith("GF") and idx.endswith("99"):
                suggested_brand = "Generic"
                if not suggested_label and mat:
                    suggested_label = mat

    hx = normalize_hex(color_hex)
    suggested_color = resolve_color_name(hx) if hx else ""

    return {
        "suggested_brand": suggested_brand,
        "suggested_material_label": suggested_label,
        "suggested_color_name": suggested_color,
    }


def parse_tray_metadata(
    *,
    raw_sub_brand: str | None = None,
    raw_material: str | None = None,
    raw_vendor: str | None = None,
    tray_info_idx: str | None = None,
) -> tuple[str, str]:
    """Extract (vendor, material_label) from Bambu AMS tray_sub_brands / vendor / tray_info_idx."""
    sub = (raw_sub_brand or "").strip()
    vendor = (raw_vendor or "").strip()
    idx = (tray_info_idx or "").strip().upper()

    matched_brand = ""
    mat_label = sub
    if sub:
        sub_low = sub.lower()
        for brand in _KNOWN_FILAMENT_VENDORS:
            prefix = brand.lower() + " "
            if sub_low.startswith(prefix):
                matched_brand = brand
                mat_label = sub[len(brand) :].strip()
                break

    if not vendor:
        if matched_brand:
            vendor = matched_brand
        elif idx.startswith("GF"):
            vendor = "Bambu Lab"

    if not mat_label and raw_material:
        mat_label = (raw_material or "").strip()

    return vendor, mat_label


def format_ams_material_display(
    vendor: str | None = None,
    material_label: str | None = None,
    material: str | None = None,
) -> str:
    """Format full material display string without duplicating vendor names."""
    v = (vendor or "").strip()
    ml = (material_label or "").strip()
    m = (material or "").strip()
    if ml:
        if v and v.lower() not in ml.lower():
            return f"{v} {ml}"
        return ml
    if v and m:
        return f"{v} {m}"
    return m or v or "Unknown"


# --------------------------------------------------------------------------- EAN
def is_valid_ean(code: str) -> bool:
    digits = re.sub(r"\D", "", code or "")
    if len(digits) not in (8, 12, 13, 14):
        return False
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


@lru_cache
def _load_db() -> dict[str, dict[str, Any]]:
    try:
        return json.loads(_DB_PATH.read_text(encoding="utf-8")).get("entries", {})
    except Exception:
        return {}


def extract_filament_attributes_from_text(text: str) -> dict[str, Any]:
    """Heuristic prefill from a product title such as 'Prusament PETG Galaxy Black 1.75mm 1kg'."""
    raw = text or ""
    attrs: dict[str, Any] = {}
    for tok in re.findall(r"[A-Za-z]+", raw):
        mat = normalize_material(tok)
        if mat:
            attrs["material"] = mat
            break
    dia = re.search(r"\b(1[.,]75|2[.,]85|3[.,]0)\s*mm\b", raw, re.IGNORECASE)
    attrs["diameter_mm"] = float(dia.group(1).replace(",", ".")) if dia else DEFAULT_DIAMETER_MM
    wt = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(kg|g)\b", raw, re.IGNORECASE)
    if wt:
        val = float(wt.group(1).replace(",", "."))
        attrs["net_weight_g"] = val * 1000 if wt.group(2).lower() == "kg" else val
    hx = re.search(r"#([0-9a-fA-F]{6})\b", raw)
    if hx:
        attrs["color_hex"] = "#" + hx.group(1).upper()
    return attrs


def lookup_ean(ean: str, *, hint_text: str = "") -> dict[str, Any]:
    """Resolve an EAN offline: local catalog first, then heuristic prefill from optional hint text."""
    code = re.sub(r"\D", "", ean or "")
    result: dict[str, Any] = {"ean": code, "valid": is_valid_ean(code), "source": "none", "attributes": {}}
    if not result["valid"]:
        return result
    entry = _load_db().get(code)
    if entry:
        result["source"] = "local_db"
        result["attributes"] = {**entry, "ean": code}
        return result
    result["attributes"] = {"ean": code, "diameter_mm": DEFAULT_DIAMETER_MM}
    if hint_text.strip():
        result["source"] = "heuristic"
        result["attributes"].update(extract_filament_attributes_from_text(hint_text))
    return result


# --------------------------------------------------------------------------- RFID / NFC
def _to_text(payload: Any) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode("utf-8", errors="ignore")
    return str(payload or "")


def parse_openspool(payload: Any) -> dict[str, Any] | None:
    """Parse OpenSpool JSON (plain, or embedded in NDEF bytes) into Beaker attributes."""
    data: Any = payload if isinstance(payload, dict) else None
    if data is None:
        text = _to_text(payload)
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except ValueError:
            return None
    if not isinstance(data, dict) or str(data.get("protocol", "")).lower() != "openspool":
        return None
    attrs: dict[str, Any] = {"diameter_mm": DEFAULT_DIAMETER_MM}
    mat = normalize_material(str(data.get("type") or ""))
    if mat:
        attrs["material"] = mat
    if data.get("brand"):
        attrs["brand"] = str(data["brand"])
    hx = normalize_hex(str(data.get("color_hex") or ""))
    if hx:
        attrs["color_hex"] = hx
    lo, hi = data.get("min_temp"), data.get("max_temp")
    if lo and hi:
        attrs["temp_nozzle"] = f"{lo}-{hi}"
    elif hi or lo:
        attrs["temp_nozzle"] = str(hi or lo)
    if data.get("bed_min_temp") and data.get("bed_max_temp"):
        attrs["temp_bed"] = f"{data['bed_min_temp']}-{data['bed_max_temp']}"
    return {"format": "openspool", "attributes": attrs}


_BAMBU_MATERIAL_PREFIX = {
    "A": "PLA", "B": "ABS", "C": "PC", "G": "PETG", "N": "PA", "S": "ASA", "U": "TPU",
}


def _block(blocks: dict[Any, Any], idx: int) -> bytes | None:
    raw = blocks.get(idx, blocks.get(str(idx)))
    if raw is None:
        return None
    b = bytes.fromhex(raw) if isinstance(raw, str) else bytes(raw)
    return b if len(b) >= 16 else None


def parse_bambu_tag(uid: str, blocks: dict[Any, Any] | None = None) -> dict[str, Any]:
    """Map a Bambu Lab MIFARE tag (UID + optional decrypted 16-byte blocks) to Beaker attributes."""
    import struct

    clean_uid = re.sub(r"[^0-9A-Fa-f]", "", uid or "").upper()
    attrs: dict[str, Any] = {"brand": "Bambu Lab", "rfid_uid": clean_uid, "diameter_mm": DEFAULT_DIAMETER_MM}
    if not blocks:
        return {"format": "bambu_uid", "attributes": attrs}
    b1, b2, b5, b6 = _block(blocks, 1), _block(blocks, 2), _block(blocks, 5), _block(blocks, 6)
    if b1:
        material_id = b1[8:16].split(b"\x00")[0].decode("ascii", errors="ignore")
        if len(material_id) >= 3 and material_id.upper().startswith("GF"):
            mat = _BAMBU_MATERIAL_PREFIX.get(material_id[2].upper())
            if mat:
                attrs["material"] = mat
    if b2:
        mat = normalize_material(b2.split(b"\x00")[0].decode("ascii", errors="ignore"))
        if mat:
            attrs["material"] = mat
    if b5:
        hx = normalize_hex(b5[0:4].hex())
        if hx:
            attrs["color_hex"] = hx
        weight = struct.unpack("<H", b5[4:6])[0]
        if weight:
            attrs["net_weight_g"] = float(weight)
        dia = struct.unpack("<f", b5[8:12])[0]
        if 1.0 < dia < 3.5:
            attrs["diameter_mm"] = round(dia, 2)
    if b6:
        bed = struct.unpack("<H", b6[6:8])[0]
        hot_max, hot_min = struct.unpack("<HH", b6[8:12])
        if hot_min and hot_max:
            attrs["temp_nozzle"] = f"{hot_min}-{hot_max}"
        if bed:
            attrs["temp_bed"] = str(bed)
    return {"format": "bambu", "attributes": attrs}


def parse_rfid_payload(payload: Any) -> dict[str, Any]:
    """Dispatcher for Web-NFC / USB-RFID reads. Returns {format, attributes} or format='unknown'."""
    if isinstance(payload, dict) and ("uid" in payload or "blocks" in payload) and "protocol" not in payload:
        return parse_bambu_tag(str(payload.get("uid") or ""), payload.get("blocks"))
    spool = parse_openspool(payload)
    if spool:
        return spool
    text = _to_text(payload).strip()
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2}[:\-\s]?){4,10}", text):
        return parse_bambu_tag(text)
    return {"format": "unknown", "attributes": {}}
