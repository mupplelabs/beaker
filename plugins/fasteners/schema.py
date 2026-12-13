from __future__ import annotations

import re
from typing import Any
from pydantic import BaseModel, Field


class FastenersAttributes(BaseModel):
    thread: str | None = Field(default=None, description="Thread designation, e.g. M3, M4, #6-32")
    length: str | None = Field(default=None, description="Nominal length, e.g. 12 mm")
    head_type: str | None = Field(default=None, description="Head style, e.g. Socket Cap, Pan Head, Countersunk, Hex")
    drive: str | None = Field(default=None, description="Drive type, e.g. Hex / Allen, Torx T10, Phillips PH2")
    standard: str | None = Field(default=None, description="Norm / standard, e.g. DIN 912, ISO 7380, DIN 934")
    material: str | None = Field(default=None, description="Material / grade, e.g. A2 Stainless, A4, 8.8 Steel, Brass, Nylon")


_METRIC_THREAD_LEN_RE = re.compile(
    r"\b(M\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b",
    re.IGNORECASE,
)
_METRIC_THREAD_ONLY_RE = re.compile(r"\b(M(?:1\.6|2|2\.5|3|4|5|6|8|10|12|14|16|20))\b", re.IGNORECASE)
_STANDARD_RE = re.compile(r"\b((?:DIN|ISO)\s*\d{2,5})\b", re.IGNORECASE)


def extract_fastener_attributes_from_text(text: str) -> dict[str, Any]:
    """Heuristic offline/fallback parser for fastener descriptions such as 'DIN 912 M3x12 A2 Torx'."""
    raw = (text or "").strip()
    low = raw.lower()
    attrs: dict[str, Any] = {}

    tl_m = _METRIC_THREAD_LEN_RE.search(raw)
    if tl_m:
        attrs["thread"] = tl_m.group(1).upper().replace(",", ".")
        attrs["length"] = f"{tl_m.group(2).replace(',', '.')} mm"
    else:
        t_m = _METRIC_THREAD_ONLY_RE.search(raw)
        if t_m:
            attrs["thread"] = t_m.group(1).upper().replace(",", ".")
        len_m = re.search(r"\b(\d+(?:[.,]\d+)?)\s*mm\b", raw, re.IGNORECASE)
        if len_m:
            attrs["length"] = f"{len_m.group(1).replace(',', '.')} mm"

    std_m = _STANDARD_RE.search(raw)
    if std_m:
        std_val = re.sub(r"\s+", " ", std_m.group(1).upper())
        attrs["standard"] = std_val
    else:
        std_val = ""

    # Head & Drive inference from keywords or DIN/ISO norms
    if any(k in low for k in ("socket cap", "cylinder", "zylinder", "din 912", "iso 4762")):
        attrs["head_type"] = "Socket Cap"
        attrs.setdefault("drive", "Hex / Allen")
    elif any(k in low for k in ("button", "pan", "linsen", "iso 7380", "din 7985")):
        attrs["head_type"] = "Button / Pan"
    elif any(k in low for k in ("countersunk", "flat head", "senkkopf", "senk", "din 7991", "din 965", "iso 10642")):
        attrs["head_type"] = "Countersunk"
    elif any(k in low for k in ("grub", "set screw", "madenschraub", "gewindestift", "din 913", "din 914")):
        attrs["head_type"] = "Grub / Set"
        attrs.setdefault("drive", "Hex / Allen")
    elif any(k in low for k in ("hex bolt", "sechskant", "din 933", "din 931", "din 934", "din 985")):
        attrs["head_type"] = "Hex"
        attrs.setdefault("drive", "External Hex")

    torx_m = re.search(r"\b(torx(?:\s*t\d+)?|tx\s*\d+|t(?:6|8|10|15|20|25|30|40))\b", raw, re.IGNORECASE)
    if torx_m:
        attrs["drive"] = torx_m.group(1).upper()
    elif any(k in low for k in ("allen", "inbus", "innensechskant", "hex socket")):
        attrs["drive"] = "Hex / Allen"
    elif any(k in low for k in ("phillips", "ph1", "ph2", "kreuzschlitz")):
        attrs["drive"] = "Phillips"
    elif any(k in low for k in ("pozidriv", "pz1", "pz2")):
        attrs["drive"] = "Pozidriv"
    elif any(k in low for k in ("slotted", "schlitz")):
        attrs["drive"] = "Slotted"

    for token, label in (
        ("a4", "A4 Stainless"),
        ("a2", "A2 Stainless"),
        ("stainless", "A2 Stainless"),
        ("edelstahl", "A2 Stainless"),
        ("v2a", "A2 Stainless"),
        ("v4a", "A4 Stainless"),
        ("12.9", "12.9 Alloy Steel"),
        ("10.9", "10.9 Steel"),
        ("8.8", "8.8 Steel"),
        ("brass", "Brass"),
        ("messing", "Brass"),
        ("nylon", "Nylon / PA"),
        ("polyamid", "Nylon / PA"),
        ("zinc", "Zinc-Plated Steel"),
        ("verzinkt", "Zinc-Plated Steel"),
    ):
        if re.search(rf"\b{re.escape(token)}\b", low):
            attrs["material"] = label
            break

    return attrs


def infer_fastener_category_slug(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("insert", "einschmelz", "einpress", "rivet", "niet")):
        return "fasteners.inserts_rivets"
    if any(k in low for k in ("standoff", "spacer", "abstandsbolzen", "distanz")):
        return "fasteners.standoffs_spacers"
    if any(k in low for k in ("washer", "scheibe", "federring", "din 125", "din 9021")):
        return "fasteners.washers"
    if any(k in low for k in ("nut", "mutter", "locknut", "din 934", "din 985")):
        return "fasteners.nuts"
    if any(k in low for k in ("pin", "clip", "circlip", "splint", "sicherungsring")):
        return "fasteners.pins_clips"
    if any(k in low for k in ("grub", "set screw", "madenschraub", "gewindestift", "din 913")):
        return "fasteners.screws_bolts.set_screws"
    if any(k in low for k in ("wood", "spax", "holzschraub", "blechschraub", "sheet")):
        return "fasteners.screws_bolts.wood_sheet"
    return "fasteners.screws_bolts.machine"
