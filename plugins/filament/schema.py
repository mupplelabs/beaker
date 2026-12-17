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


class FilamentAttributes(BaseModel):
    material: str | None = Field(default=None, description="PLA, PETG, ASA, ABS, TPU, PA or PC")
    brand: str | None = None
    color_name: str | None = None
    color_hex: str | None = Field(default=None, description="#RRGGBB")
    diameter_mm: float = DEFAULT_DIAMETER_MM
    tare_weight_g: float | None = None
    gross_weight_g: float | None = None
    net_weight_g: float | None = None
    temp_nozzle: str | None = None
    temp_bed: str | None = None
    ean: str | None = None
    rfid_uid: str | None = None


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


# --------------------------------------------------------------------------- EAN
def is_valid_ean(code: str) -> bool:
    digits = re.sub(r"\D", "", code or "")
    if len(digits) not in (8, 12, 13):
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
