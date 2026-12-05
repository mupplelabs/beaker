from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Literal

import qrcode
import qrcode.image.svg

LOC_PATTERN = re.compile(r"BKR:LOC:(\d+)", re.IGNORECASE)
ITEM_PATTERN = re.compile(r"BKR:ITEM:(\d+)", re.IGNORECASE)


@dataclass
class ParsedQrCode:
    kind: Literal["location", "item", "unknown"]
    entity_id: int | None
    raw: str


class QrService:
    """QR code SVG generation and BKR:* schema parser."""

    @staticmethod
    def format_location_code(location_id: int) -> str:
        return f"BKR:LOC:{location_id}"

    @staticmethod
    def format_item_code(item_id: int) -> str:
        return f"BKR:ITEM:{item_id}"

    @staticmethod
    def parse_code(raw_payload: str) -> ParsedQrCode:
        cleaned = (raw_payload or "").strip()
        loc_match = LOC_PATTERN.search(cleaned)
        if loc_match:
            return ParsedQrCode(kind="location", entity_id=int(loc_match.group(1)), raw=cleaned)
        item_match = ITEM_PATTERN.search(cleaned)
        if item_match:
            return ParsedQrCode(kind="item", entity_id=int(item_match.group(1)), raw=cleaned)
        return ParsedQrCode(kind="unknown", entity_id=None, raw=cleaned)

    @staticmethod
    def generate_svg(payload: str, box_size: int = 8, border: int = 2) -> str:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=box_size,
            border=border,
        )
        qr.add_data(payload)
        qr.make(fit=True)
        img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
        buf = io.BytesIO()
        img.save(buf)
        svg_str = buf.getvalue().decode("utf-8")
        # Strip XML declaration so SVG embeds cleanly inline or as response
        if svg_str.startswith("<?xml"):
            svg_str = svg_str.split("?>", 1)[-1].strip()
        return svg_str
