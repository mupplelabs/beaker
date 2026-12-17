from __future__ import annotations

import csv
import io
import math
import re
import uuid
from typing import Any

from PIL import Image, ImageOps
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import (
    Category,
    Item,
    ItemPreviewMode,
    ItemStock,
    PcbAnalysis,
    Project,
    StorageLocation,
    SystemSetting,
    TransactionReason,
    utcnow,
)
from app.schemas.pcb import (
    PcbAddToBomRequest,
    PcbAddToInventoryRequest,
    PcbAnalysisSaveRequest,
    PcbNormalizedBox,
    PcbRegionAnalyzeRequest,
    PcbTraceOverlay,
    PcbVisionAnalysisSchema,
    normalize_box_kind,
    normalize_diagnostic_status,
    normalize_silkscreen_kind,
)
from app.services.auth_service import CurrentUserContext
from app.services.eseries_stock_service import ESeriesStockService
from app.services.hardware_service import LocationHardwareService
from app.services.image_service import ImageService
from app.services.inventory_service import InventoryService
from app.services.llm_service import LLMService
from app.services.project_service import ProjectService
from app.services.settings_service import SettingsService


PCB_VISION_SYSTEM_PROMPT = (
    "You are BEAKER PCB Inspector v2, an expert electronics reverse-engineering and optical fault-finding vision assistant. "
    "Analyze the provided PCB photo carefully and return structured JSON containing:\n"
    "1. `board_title`: Exact board/module name if identifiable (e.g., 'ESP32-DevKitC V4', 'Arduino Nano V3', 'Custom Power Board').\n"
    "2. `board_revision`: Silkscreen revision string if visible (e.g., 'Rev 1.4', 'V2.1', or null).\n"
    "3. `board_summary`: Concise 1-2 sentence functional summary of the board architecture.\n"
    "4. `components`: Distinct onboard ICs, voltage regulators, crystals/oscillators, connectors, transistors, diodes, and key passives "
    "(up to 20 components). Read `ocr_text` line-by-line FIRST before naming `part_name` and `mpn`. Include normalized [0.0..1.0] "
    "bounding boxes (`ymin`, `xmin`, `ymax`, `xmax`), `designator` (exact nearby silkscreen like 'U1', 'R12', 'C3', 'TP1'; NEVER output generic "
    "question-mark placeholders like 'F?', 'C?', 'R?', or '?' — if unlabeled, use a concrete type/pad label like 'TP1', 'GND Pad', 'SMD Cap', 'LED', or 'SMD Fuse'), "
    "`package` (e.g. 'SOT-223', 'QFN-28', 'SOIC-8', '0603'), `value`, `role`, and `confidence`.\n"
    "5. `silkscreen_markers`: Readable PCB silkscreen labels, pinout headers, power rails, test points, jumper pads, and revision markings "
    "(such as 'BOOT', 'EN', 'RST', '3V3', '5V', 'GND', 'TX0', 'RX0', 'SDA', 'SCL', 'TP1', 'JP1', 'Rev 1.2') with `kind` "
    "('pin' | 'power' | 'test_point' | 'revision' | 'jumper' | 'label') and normalized [0.0..1.0] bounding box (`ymin`, `xmin`, `ymax`, `xmax`)."
)


PCB_ROI_VISION_SYSTEM_PROMPT = (
    "You are BEAKER PCB Inspector Zoom-Region (ROI) Micro-Analyzer. "
    "The provided image is a high-resolution zoomed-in crop of a specific region on a PCB. "
    "Focus exclusively on missed micro-details inside this cropped region:\n"
    "1. Test points & probe pads (`TP1`, `GND Pad`, `3V3 Pad`, gold test pads, jumper pads).\n"
    "2. Small SMD components (`0402`/`0603`/`0805` resistors, decoupling capacitors, LEDs, fuses, SOT-23 transistors/diodes, crystal oscillators, ICs).\n"
    "3. Fine silkscreen labels, pin numbers, rail markings (`3V3`, `5V`, `GND`, `SDA`, `SCL`, `TX`, `RX`, `RST`, `BOOT`).\n"
    "NEVER output generic question-mark placeholders like `F?`, `C?`, `R?`, `TP?`, or `?` for `designator` or `label`. "
    "If no silkscreen designator is visible next to a component or pad, assign a concrete descriptive type or sequential label "
    "(`TP1`, `GND Pad`, `SMD Cap`, `SMD Res`, `LED`, `SMD Fuse`).\n"
    "Return normalized [0.0..1.0] bounding boxes (`ymin`, `xmin`, `ymax`, `xmax`) RELATIVE TO THIS CROPPED IMAGE."
)

PCB_ROI_DEDUP_IOU_THRESHOLD = 0.45


def _bbox_iou(a: dict[str, float], b: dict[str, float]) -> float:
    ix0 = max(float(a.get("xmin", 0.0)), float(b.get("xmin", 0.0)))
    iy0 = max(float(a.get("ymin", 0.0)), float(b.get("ymin", 0.0)))
    ix1 = min(float(a.get("xmax", 0.0)), float(b.get("xmax", 0.0)))
    iy1 = min(float(a.get("ymax", 0.0)), float(b.get("ymax", 0.0)))
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(
        1e-6,
        (float(a.get("xmax", 0.0)) - float(a.get("xmin", 0.0)))
        * (float(a.get("ymax", 0.0)) - float(a.get("ymin", 0.0))),
    )
    area_b = max(
        1e-6,
        (float(b.get("xmax", 0.0)) - float(b.get("xmin", 0.0)))
        * (float(b.get("ymax", 0.0)) - float(b.get("ymin", 0.0))),
    )
    return inter / max(1e-6, area_a + area_b - inter)


def _bbox_center_dist(a: dict[str, float], b: dict[str, float]) -> float:
    acx = (float(a.get("xmin", 0.0)) + float(a.get("xmax", 0.0))) * 0.5
    acy = (float(a.get("ymin", 0.0)) + float(a.get("ymax", 0.0))) * 0.5
    bcx = (float(b.get("xmin", 0.0)) + float(b.get("xmax", 0.0))) * 0.5
    bcy = (float(b.get("ymin", 0.0)) + float(b.get("ymax", 0.0))) * 0.5
    return math.hypot(acx - bcx, acy - bcy)


def transform_roi_bbox_to_board(local_box: dict[str, Any], roi: dict[str, float]) -> dict[str, float]:
    """Project an ROI-local [0..1] bounding box back onto full-board [0..1] coordinates."""
    rx = float(roi.get("x", 0.0))
    ry = float(roi.get("y", 0.0))
    rw = float(roi.get("w", 1.0))
    rh = float(roi.get("h", 1.0))
    lx0 = max(0.0, min(1.0, float(local_box.get("xmin", 0.1))))
    ly0 = max(0.0, min(1.0, float(local_box.get("ymin", 0.1))))
    lx1 = max(lx0 + 0.01, min(1.0, float(local_box.get("xmax", min(1.0, lx0 + 0.12)))))
    ly1 = max(ly0 + 0.01, min(1.0, float(local_box.get("ymax", min(1.0, ly0 + 0.12)))))
    return PcbNormalizedBox(
        xmin=rx + lx0 * rw,
        ymin=ry + ly0 * rh,
        xmax=rx + lx1 * rw,
        ymax=ry + ly1 * rh,
    ).normalized_dict()


def _build_pcb_openai_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "board_title": {"type": "string"},
            "board_revision": {"type": ["string", "null"]},
            "board_summary": {"type": "string"},
            "components": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "ocr_text": {"type": "string"},
                        "designator": {"type": "string"},
                        "part_name": {"type": "string"},
                        "mpn": {"type": ["string", "null"]},
                        "package": {"type": "string"},
                        "value": {"type": ["string", "null"]},
                        "role": {"type": "string"},
                        "component_class": {"type": "string"},
                        "ymin": {"type": "number"},
                        "xmin": {"type": "number"},
                        "ymax": {"type": "number"},
                        "xmax": {"type": "number"},
                        "confidence": {"type": "number"},
                    },
                    "required": [
                        "ocr_text",
                        "designator",
                        "part_name",
                        "mpn",
                        "package",
                        "value",
                        "role",
                        "component_class",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                        "confidence",
                    ],
                },
            },
            "silkscreen_markers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "label": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": ["pin", "power", "test_point", "revision", "jumper", "label"],
                        },
                        "ymin": {"type": "number"},
                        "xmin": {"type": "number"},
                        "ymax": {"type": "number"},
                        "xmax": {"type": "number"},
                    },
                    "required": ["label", "kind", "ymin", "xmin", "ymax", "xmax"],
                },
            },
        },
        "required": [
            "board_title",
            "board_revision",
            "board_summary",
            "components",
            "silkscreen_markers",
        ],
    }


def _build_pcb_gemini_schema() -> dict[str, Any]:
    return {
        "type": "OBJECT",
        "properties": {
            "board_title": {"type": "STRING"},
            "board_revision": {"type": "STRING", "nullable": True},
            "board_summary": {"type": "STRING"},
            "components": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "ocr_text": {"type": "STRING"},
                        "designator": {"type": "STRING"},
                        "part_name": {"type": "STRING"},
                        "mpn": {"type": "STRING", "nullable": True},
                        "package": {"type": "STRING"},
                        "value": {"type": "STRING", "nullable": True},
                        "role": {"type": "STRING"},
                        "component_class": {"type": "STRING"},
                        "ymin": {"type": "NUMBER"},
                        "xmin": {"type": "NUMBER"},
                        "ymax": {"type": "NUMBER"},
                        "xmax": {"type": "NUMBER"},
                        "confidence": {"type": "NUMBER"},
                    },
                    "required": [
                        "ocr_text",
                        "designator",
                        "part_name",
                        "package",
                        "role",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                        "confidence",
                    ],
                },
            },
            "silkscreen_markers": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "label": {"type": "STRING"},
                        "kind": {"type": "STRING"},
                        "ymin": {"type": "NUMBER"},
                        "xmin": {"type": "NUMBER"},
                        "ymax": {"type": "NUMBER"},
                        "xmax": {"type": "NUMBER"},
                    },
                    "required": ["label", "kind", "ymin", "xmin", "ymax", "xmax"],
                },
            },
        },
        "required": ["board_title", "board_summary", "components", "silkscreen_markers"],
    }


# Offline reference profiles with spatial bounding boxes & silkscreen jump-marks
_OFFLINE_BOARD_PROFILES: tuple[
    tuple[
        tuple[str, ...],
        str,
        str,
        str,
        list[dict[str, Any]],
        list[dict[str, Any]],
    ],
    ...,
] = (
    (
        ("esp32-devkit", "esp32 devkit", "esp32-wroom", "esp32 wroom"),
        "ESP32-DevKitC (ESP32-WROOM-32)",
        "Rev V4",
        "Wi-Fi + BLE development board featuring ESP32-WROOM-32D module, CP2102N USB-UART bridge, and AMS1117-3.3 LDO.",
        [
            {
                "designator": "U1",
                "part_name": "ESP32-WROOM-32D",
                "mpn": "ESP32-WROOM-32D",
                "ocr_text": "ESP32-WROOM-32D\nFCC ID: 2AC7Z",
                "role": "Wi-Fi / BLE SoC Module",
                "package": "Module-38Pin",
                "query": "ESP32-WROOM",
                "bbox": {"xmin": 0.24, "ymin": 0.08, "xmax": 0.76, "ymax": 0.44},
            },
            {
                "designator": "U2",
                "part_name": "CP2102N",
                "mpn": "CP2102N-A02-GQFN28",
                "ocr_text": "SILABS\nCP2102N",
                "role": "USB-to-UART Bridge",
                "package": "QFN-28",
                "query": "CP2102",
                "bbox": {"xmin": 0.42, "ymin": 0.56, "xmax": 0.58, "ymax": 0.70},
            },
            {
                "designator": "U3",
                "part_name": "AMS1117-3.3",
                "mpn": "AMS1117-3.3",
                "ocr_text": "AMS1117\n3.3 2418",
                "role": "3.3V 1A LDO Regulator",
                "package": "SOT-223",
                "value": "3.3V",
                "query": "AMS1117-3.3",
                "bbox": {"xmin": 0.22, "ymin": 0.54, "xmax": 0.37, "ymax": 0.70},
            },
            {
                "designator": "Q1/Q2",
                "part_name": "S8050",
                "mpn": "S8050",
                "ocr_text": "J3Y",
                "role": "Auto-Reset NPN Transistor Pair",
                "package": "SOT-23",
                "query": "S8050",
                "bbox": {"xmin": 0.62, "ymin": 0.57, "xmax": 0.74, "ymax": 0.68},
            },
            {
                "designator": "D1",
                "part_name": "SS14 / MBR0520",
                "mpn": "SS14",
                "ocr_text": "SS14",
                "role": "USB 5V Reverse-Protection Schottky",
                "package": "SMA / SOD-123",
                "query": "SS14",
                "bbox": {"xmin": 0.26, "ymin": 0.74, "xmax": 0.38, "ymax": 0.83},
            },
            {
                "designator": "C1/C2",
                "part_name": "100 nF MLCC",
                "role": "3.3V Rail Decoupling Capacitor",
                "package": "0603",
                "value": "100 nF",
                "query": "100nF",
                "passive_kind": "capacitor",
                "bbox": {"xmin": 0.38, "ymin": 0.47, "xmax": 0.48, "ymax": 0.53},
            },
            {
                "designator": "C3",
                "part_name": "10 µF MLCC",
                "role": "LDO Output Bulk Capacitor",
                "package": "0805",
                "value": "10 µF",
                "query": "10uF",
                "passive_kind": "capacitor",
                "bbox": {"xmin": 0.22, "ymin": 0.46, "xmax": 0.34, "ymax": 0.53},
            },
            {
                "designator": "R1/R2",
                "part_name": "10 kΩ Resistor",
                "ocr_text": "103",
                "role": "EN / Boot Pull-Up Resistor",
                "package": "0603",
                "value": "10 kΩ",
                "query": "10k",
                "passive_kind": "resistor",
                "bbox": {"xmin": 0.52, "ymin": 0.47, "xmax": 0.63, "ymax": 0.53},
            },
        ],
        [
            {"label": "3V3", "kind": "power", "xmin": 0.06, "ymin": 0.14, "xmax": 0.16, "ymax": 0.20},
            {"label": "EN", "kind": "pin", "xmin": 0.06, "ymin": 0.22, "xmax": 0.16, "ymax": 0.28},
            {"label": "GND", "kind": "power", "xmin": 0.06, "ymin": 0.76, "xmax": 0.16, "ymax": 0.82},
            {"label": "5V", "kind": "power", "xmin": 0.06, "ymin": 0.84, "xmax": 0.16, "ymax": 0.90},
            {"label": "BOOT", "kind": "pin", "xmin": 0.64, "ymin": 0.82, "xmax": 0.78, "ymax": 0.91},
            {"label": "TX0", "kind": "pin", "xmin": 0.84, "ymin": 0.24, "xmax": 0.94, "ymax": 0.30},
            {"label": "RX0", "kind": "pin", "xmin": 0.84, "ymin": 0.32, "xmax": 0.94, "ymax": 0.38},
            {"label": "Rev V4", "kind": "revision", "xmin": 0.40, "ymin": 0.88, "xmax": 0.60, "ymax": 0.95},
        ],
    ),
    (
        ("arduino nano", "nano v3", "atmega328p nano"),
        "Arduino Nano V3 (ATmega328P / CH340)",
        "Rev 3.0",
        "Compact 5V AVR microcontroller board with ATmega328P-AU, CH340G USB-serial bridge, and 16 MHz clock.",
        [
            {
                "designator": "U1",
                "part_name": "ATmega328P-AU",
                "mpn": "ATMEGA328P-AU",
                "ocr_text": "MEGA328P\nAU 2342",
                "role": "8-bit AVR Microcontroller",
                "package": "TQFP-32",
                "query": "ATmega328P",
                "bbox": {"xmin": 0.33, "ymin": 0.32, "xmax": 0.67, "ymax": 0.62},
            },
            {
                "designator": "U2",
                "part_name": "CH340G",
                "mpn": "CH340G",
                "ocr_text": "WCH\nCH340G",
                "role": "USB-to-Serial Bridge",
                "package": "SOIC-16",
                "query": "CH340G",
                "bbox": {"xmin": 0.36, "ymin": 0.68, "xmax": 0.64, "ymax": 0.83},
            },
            {
                "designator": "U3",
                "part_name": "AMS1117-5.0",
                "mpn": "AMS1117-5.0",
                "ocr_text": "AMS1117\n5.0",
                "role": "5.0V LDO Voltage Regulator",
                "package": "SOT-223",
                "value": "5.0V",
                "query": "AMS1117-5.0",
                "bbox": {"xmin": 0.22, "ymin": 0.14, "xmax": 0.42, "ymax": 0.26},
            },
            {
                "designator": "Y1",
                "part_name": "16 MHz Resonator / Crystal",
                "role": "MCU System Clock",
                "package": "SMD-3213",
                "value": "16 MHz",
                "query": "16MHz",
                "bbox": {"xmin": 0.68, "ymin": 0.43, "xmax": 0.80, "ymax": 0.52},
            },
            {
                "designator": "D1",
                "part_name": "SS14",
                "mpn": "SS14",
                "ocr_text": "SS14",
                "role": "VUSB Auto-Selector Schottky Diode",
                "package": "SMA",
                "query": "SS14",
                "bbox": {"xmin": 0.55, "ymin": 0.14, "xmax": 0.72, "ymax": 0.24},
            },
            {
                "designator": "R1–R4",
                "part_name": "1 kΩ Resistor",
                "ocr_text": "102",
                "role": "UART Series & LED Current Limiter",
                "package": "0603",
                "value": "1 kΩ",
                "query": "1k",
                "passive_kind": "resistor",
                "bbox": {"xmin": 0.24, "ymin": 0.64, "xmax": 0.34, "ymax": 0.72},
            },
            {
                "designator": "C1–C4",
                "part_name": "100 nF MLCC",
                "role": "VCC & DTR Auto-Reset Capacitor",
                "package": "0603",
                "value": "100 nF",
                "query": "100nF",
                "passive_kind": "capacitor",
                "bbox": {"xmin": 0.66, "ymin": 0.64, "xmax": 0.76, "ymax": 0.72},
            },
        ],
        [
            {"label": "VIN", "kind": "power", "xmin": 0.06, "ymin": 0.14, "xmax": 0.17, "ymax": 0.20},
            {"label": "GND", "kind": "power", "xmin": 0.06, "ymin": 0.22, "xmax": 0.17, "ymax": 0.28},
            {"label": "5V", "kind": "power", "xmin": 0.06, "ymin": 0.30, "xmax": 0.17, "ymax": 0.36},
            {"label": "3V3", "kind": "power", "xmin": 0.83, "ymin": 0.22, "xmax": 0.94, "ymax": 0.28},
            {"label": "RST", "kind": "pin", "xmin": 0.42, "ymin": 0.24, "xmax": 0.58, "ymax": 0.30},
            {"label": "ICSP", "kind": "jumper", "xmin": 0.38, "ymin": 0.04, "xmax": 0.62, "ymax": 0.11},
            {"label": "Rev 3.0", "kind": "revision", "xmin": 0.38, "ymin": 0.88, "xmax": 0.62, "ymax": 0.95},
        ],
    ),
    (
        ("bluepill", "blue pill", "stm32f103c8"),
        "STM32F103C8T6 BluePill",
        "Rev 1.3",
        "ARM Cortex-M3 72 MHz minimum system board with dual oscillators, BOOT0/BOOT1 jumpers, and SWD header.",
        [
            {
                "designator": "U1",
                "part_name": "STM32F103C8T6",
                "mpn": "STM32F103C8T6",
                "ocr_text": "STM32\nF103C8T6",
                "role": "ARM Cortex-M3 72MHz MCU",
                "package": "LQFP-48",
                "query": "STM32F103",
                "bbox": {"xmin": 0.34, "ymin": 0.34, "xmax": 0.66, "ymax": 0.64},
            },
            {
                "designator": "U2",
                "part_name": "RT9193-33 / ME6211C33",
                "mpn": "ME6211C33M5G",
                "ocr_text": "S2KL",
                "role": "3.3V 300mA Low-Noise LDO",
                "package": "SOT-23-5",
                "value": "3.3V",
                "query": "ME6211",
                "bbox": {"xmin": 0.24, "ymin": 0.20, "xmax": 0.36, "ymax": 0.30},
            },
            {
                "designator": "Y1",
                "part_name": "8 MHz Crystal",
                "role": "HSE High-Speed Clock",
                "package": "HC-49S",
                "value": "8 MHz",
                "query": "8MHz",
                "bbox": {"xmin": 0.68, "ymin": 0.40, "xmax": 0.82, "ymax": 0.50},
            },
            {
                "designator": "Y2",
                "part_name": "32.768 kHz Crystal",
                "role": "LSE RTC Clock",
                "package": "Cylinder 3x8mm",
                "value": "32.768 kHz",
                "query": "32.768kHz",
                "bbox": {"xmin": 0.68, "ymin": 0.52, "xmax": 0.82, "ymax": 0.60},
            },
            {
                "designator": "R10",
                "part_name": "1.5 kΩ Resistor",
                "ocr_text": "152",
                "role": "USB D+ Pull-Up Resistor",
                "package": "0603",
                "value": "1.5 kΩ",
                "query": "1.5k",
                "passive_kind": "resistor",
                "bbox": {"xmin": 0.24, "ymin": 0.68, "xmax": 0.34, "ymax": 0.75},
            },
            {
                "designator": "C1–C5",
                "part_name": "100 nF MLCC",
                "role": "VDD Decoupling Capacitor",
                "package": "0603",
                "value": "100 nF",
                "query": "100nF",
                "passive_kind": "capacitor",
                "bbox": {"xmin": 0.38, "ymin": 0.67, "xmax": 0.48, "ymax": 0.74},
            },
        ],
        [
            {"label": "BOOT0", "kind": "jumper", "xmin": 0.34, "ymin": 0.76, "xmax": 0.50, "ymax": 0.83},
            {"label": "BOOT1", "kind": "jumper", "xmin": 0.52, "ymin": 0.76, "xmax": 0.68, "ymax": 0.83},
            {"label": "SWDIO", "kind": "pin", "xmin": 0.38, "ymin": 0.06, "xmax": 0.52, "ymax": 0.13},
            {"label": "SWCLK", "kind": "pin", "xmin": 0.54, "ymin": 0.06, "xmax": 0.68, "ymax": 0.13},
            {"label": "3V3", "kind": "power", "xmin": 0.06, "ymin": 0.16, "xmax": 0.17, "ymax": 0.22},
            {"label": "GND", "kind": "power", "xmin": 0.06, "ymin": 0.24, "xmax": 0.17, "ymax": 0.30},
        ],
    ),
    (
        ("raspberry pi pico", "rp2040", "pi pico"),
        "Raspberry Pi Pico (RP2040)",
        "Rev B2",
        "Dual Cortex-M0+ RP2040 microcontroller board with 2MB QSPI NOR Flash and RT6150 buck-boost SMPS.",
        [
            {
                "designator": "U1",
                "part_name": "RP2040",
                "mpn": "RP2040",
                "ocr_text": "RP2-B2\n2120",
                "role": "Dual Cortex-M0+ Microcontroller",
                "package": "QFN-56",
                "query": "RP2040",
                "bbox": {"xmin": 0.35, "ymin": 0.38, "xmax": 0.65, "ymax": 0.62},
            },
            {
                "designator": "U3",
                "part_name": "W25Q16JVUXIQ",
                "mpn": "W25Q16JVUXIQ",
                "ocr_text": "25Q16JVIQ",
                "role": "2MB QSPI NOR Flash",
                "package": "USON-8 / SOIC-8",
                "query": "W25Q16",
                "bbox": {"xmin": 0.36, "ymin": 0.66, "xmax": 0.50, "ymax": 0.76},
            },
            {
                "designator": "U2",
                "part_name": "RT6150B-33GQW",
                "mpn": "RT6150B-33GQW",
                "ocr_text": "6150B",
                "role": "3.3V Buck-Boost SMPS",
                "package": "WDFN-10",
                "value": "3.3V",
                "query": "RT6150",
                "bbox": {"xmin": 0.52, "ymin": 0.18, "xmax": 0.68, "ymax": 0.28},
            },
            {
                "designator": "Y1",
                "part_name": "12 MHz Crystal",
                "role": "Reference Oscillator",
                "package": "SMD-3225",
                "value": "12 MHz",
                "query": "12MHz",
                "bbox": {"xmin": 0.54, "ymin": 0.66, "xmax": 0.66, "ymax": 0.75},
            },
            {
                "designator": "C1–C8",
                "part_name": "100 nF MLCC",
                "role": "Core & IO Decoupling",
                "package": "0402",
                "value": "100 nF",
                "query": "100nF",
                "passive_kind": "capacitor",
                "bbox": {"xmin": 0.25, "ymin": 0.44, "xmax": 0.33, "ymax": 0.52},
            },
        ],
        [
            {"label": "BOOTSEL", "kind": "pin", "xmin": 0.38, "ymin": 0.24, "xmax": 0.54, "ymax": 0.32},
            {"label": "3V3", "kind": "power", "xmin": 0.83, "ymin": 0.20, "xmax": 0.94, "ymax": 0.26},
            {"label": "VSYS", "kind": "power", "xmin": 0.83, "ymin": 0.12, "xmax": 0.94, "ymax": 0.18},
            {"label": "GND", "kind": "power", "xmin": 0.06, "ymin": 0.20, "xmax": 0.17, "ymax": 0.26},
            {"label": "SWDIO", "kind": "pin", "xmin": 0.36, "ymin": 0.88, "xmax": 0.50, "ymax": 0.95},
            {"label": "TP1", "kind": "test_point", "xmin": 0.24, "ymin": 0.14, "xmax": 0.34, "ymax": 0.20},
        ],
    ),
)

_TOKEN_MPN_RE = re.compile(r"\b([A-Z]{2,6}\d{2,5}[A-Z0-9.\-]{0,10})\b")
_SILKSCREEN_TOKEN_RE = re.compile(
    r"\b(BOOT0?|BOOTSEL|EN|RST|RESET|3V3|3\.3V|5V|12V|VCC|VDD|VIN|GND|TX0?|RX0?|SDA|SCL|SCK|MOSI|MISO|SWDIO|SWCLK|TP\d+|JP\d+|REV\s*[A-Z0-9.]+|V\d+\.\d+)\b",
    re.IGNORECASE,
)


_GENERIC_DESIGNATOR_TOKENS = frozenset(
    {
        "",
        "?",
        "UNKNOWN",
        "UNLABELED",
        "UNMARKED",
        "NONE",
        "N/A",
        "NA",
        "NULL",
        "-",
        "—",
        "TBD",
        "COMPONENT",
        "PART",
        "PAD",
        "SMD",
    }
)


def _is_generic_designator_placeholder(raw_des: str) -> bool:
    cleaned = (raw_des or "").strip()
    if not cleaned or "?" in cleaned:
        return True
    up = cleaned.upper()
    if up in _GENERIC_DESIGNATOR_TOKENS:
        return True
    if re.fullmatch(r"#\d+", up):
        return True
    return False


def _allocate_unique_designator(
    base: str,
    used_designators: set[str] | None,
    *,
    numbered_prefix: bool = False,
) -> str:
    used = used_designators if used_designators is not None else set()
    if numbered_prefix:
        n = 1
        while f"{base}{n}".upper() in used:
            n += 1
        chosen = f"{base}{n}"
        used.add(chosen.upper())
        return chosen

    if base.upper() not in used:
        used.add(base.upper())
        return base
    n = 2
    while f"{base} {n}".upper() in used:
        n += 1
    chosen = f"{base} {n}"
    used.add(chosen.upper())
    return chosen


def _resolve_concrete_designator_and_name(
    raw: dict[str, Any],
    idx: int,
    used_designators: set[str] | None = None,
) -> tuple[str, str]:
    raw_des = str(raw.get("designator") or "").strip()[:40]
    raw_name = str(raw.get("part_name") or raw.get("name") or raw.get("query") or "").strip()[:200]
    ocr = str(raw.get("ocr_text") or "").strip()
    cls_str = str(raw.get("component_class") or raw.get("box_kind") or "").strip().lower()
    role = str(raw.get("role") or "").strip()
    pkg = str(raw.get("package") or "").strip()
    val = str(raw.get("value") or "").strip()

    if not _is_generic_designator_placeholder(raw_des):
        if used_designators is not None:
            used_designators.add(raw_des.upper())
        clean_name = raw_name if (raw_name and "?" not in raw_name) else f"Component {raw_des}"
        return raw_des, clean_name

    prefix_match = re.match(r"^([A-Za-z]+)\?+$", raw_des)
    prefix = prefix_match.group(1).upper() if prefix_match else ""
    blob = f"{cls_str} {raw_name} {role} {pkg} {ocr}".lower()

    default_name = raw_name if (raw_name and "?" not in raw_name and not raw_name.lower().startswith("unknown")) else ""

    if re.fullmatch(r"TP\d+[A-Z0-9_]*", ocr, re.IGNORECASE):
        des = _allocate_unique_designator(ocr.upper(), used_designators)
        return des, (default_name or f"Probe Testpad {des}")

    ocr_up = ocr.upper()
    if ocr_up in {"GND", "AGND", "DGND", "PGND"} or (
        "gnd" in blob and (cls_str == "test_point" or prefix == "TP" or "pad" in blob or "test" in blob)
    ):
        des = _allocate_unique_designator("GND Pad", used_designators)
        return des, (default_name or "Ground Probe Pad")

    if ocr_up in {"3V3", "3.3V", "5V", "12V", "VCC", "VDD", "VIN", "VBAT", "VBUS", "SDA", "SCL", "TX", "RX", "RST", "BOOT"} and (
        cls_str == "test_point" or prefix == "TP" or "pad" in blob or "test" in blob or not default_name
    ):
        rail = "3V3" if ocr_up == "3.3V" else ocr_up
        des = _allocate_unique_designator(f"{rail} Pad", used_designators)
        return des, (default_name or f"{rail} Rail Test Pad")

    if (
        cls_str in ("test_point", "testpoint", "tp", "probe")
        or prefix == "TP"
        or any(k in blob for k in ("test_point", "testpoint", "test point", "testpad", "test pad", "probe pad"))
    ):
        des = _allocate_unique_designator("TP", used_designators, numbered_prefix=True)
        return des, (default_name or f"Probe Testpad {des}")

    if prefix == "LED" or "led" in blob:
        des = _allocate_unique_designator("LED", used_designators)
        return des, (default_name or "SMD Status LED")

    if prefix == "F" or any(k in blob for k in ("fuse", "polyfuse", "ptc")):
        base_lbl = "PTC Fuse" if ("ptc" in blob or "poly" in blob) else "SMD Fuse"
        des = _allocate_unique_designator(base_lbl, used_designators)
        return des, (default_name or "SMD Resettable Fuse")

    if prefix == "C" or "capacitor" in blob or "mlcc" in blob or re.search(r"\bcap\b", blob):
        des = _allocate_unique_designator("SMD Cap", used_designators)
        fallback_cap = f"{val} SMD Capacitor" if val and "?" not in val else "SMD Ceramic Capacitor"
        return des, (default_name or fallback_cap)

    if prefix == "R" or "resistor" in blob or re.search(r"\bres\b", blob):
        des = _allocate_unique_designator("SMD Res", used_designators)
        fallback_res = f"{val} SMD Resistor" if val and "?" not in val else "SMD Chip Resistor"
        return des, (default_name or fallback_res)

    if prefix == "D" or any(k in blob for k in ("diode", "schottky", "tvs", "zener")):
        des = _allocate_unique_designator("SMD Diode", used_designators)
        return des, (default_name or "SMD Diode")

    if prefix in ("L", "FB") or any(k in blob for k in ("ferrite", "inductor", "coil", "choke")):
        base_ind = "Ferrite Bead" if ("ferrite" in blob or prefix == "FB") else "Inductor"
        des = _allocate_unique_designator(base_ind, used_designators)
        return des, (default_name or f"SMD {base_ind}")

    if prefix == "Q" or any(k in blob for k in ("mosfet", "transistor", "bjt")):
        base_tr = "MOSFET" if "mosfet" in blob else "Transistor"
        des = _allocate_unique_designator(base_tr, used_designators)
        return des, (default_name or f"SMD {base_tr}")

    if prefix in ("Y", "X") or any(k in blob for k in ("crystal", "oscillator", "resonator")):
        des = _allocate_unique_designator("Crystal", used_designators)
        return des, (default_name or "Quartz Crystal Oscillator")

    if prefix in ("SW", "S", "BTN") or any(k in blob for k in ("button", "switch", "tact")):
        des = _allocate_unique_designator("Tact Switch", used_designators)
        return des, (default_name or "Tactile Pushbutton")

    if prefix in ("J", "CN", "CON", "P") or any(k in blob for k in ("usb", "header", "connector", "socket")):
        base_con = "USB Port" if "usb" in blob else ("Pin Header" if "header" in blob else "Connector")
        des = _allocate_unique_designator(base_con, used_designators)
        return des, (default_name or base_con)

    if prefix in ("U", "IC") or cls_str == "ic" or any(k in blob for k in ("regulator", "ldo", "mcu", "ic")):
        base_ic = "LDO Reg" if ("regulator" in blob or "ldo" in blob) else "SMD IC"
        des = _allocate_unique_designator(base_ic, used_designators)
        return des, (default_name or base_ic)

    if ocr and "?" not in ocr and 2 <= len(ocr) <= 10 and re.fullmatch(r"[A-Za-z0-9._-]+", ocr):
        des = _allocate_unique_designator(ocr.upper(), used_designators)
        return des, (default_name or f"SMD Part ({ocr})")

    des = _allocate_unique_designator("TP", used_designators, numbered_prefix=True)
    return des, (default_name or f"Probe Pad {des}")


def _normalize_component_dict(
    raw: dict[str, Any],
    idx: int,
    *,
    used_designators: set[str] | None = None,
) -> dict[str, Any]:
    comp_id = str(raw.get("id") or f"comp-{idx}").strip()
    designator, part_name = _resolve_concrete_designator_and_name(raw, idx, used_designators=used_designators)
    mpn = str(raw.get("mpn") or "").strip()[:120] or None
    package = str(raw.get("package") or "").strip()[:80]
    value = str(raw.get("value") or "").strip()[:80] or None
    role = str(raw.get("role") or "Onboard Component").strip()[:240]
    ocr_text = str(raw.get("ocr_text") or "").strip()[:400]
    notes = str(raw.get("notes") or raw.get("note") or "").strip()[:2000]
    datasheet_url = str(raw.get("datasheet_url") or "").strip()[:500] or None
    query = str(raw.get("query") or mpn or value or part_name).strip()[:120]
    box_kind = normalize_box_kind(
        raw.get("box_kind") or raw.get("component_class"),
        designator=designator,
    )
    measured_voltage = str(raw.get("measured_voltage") or raw.get("voltage") or "").strip()[:64]
    measured_resistance = str(raw.get("measured_resistance") or raw.get("resistance") or "").strip()[:64]
    signal_note = str(raw.get("signal_note") or raw.get("signal") or "").strip()[:120]
    status = normalize_diagnostic_status(raw.get("status") or raw.get("diag"))

    p_kind = str(raw.get("passive_kind") or "").strip().lower()
    if p_kind not in ("resistor", "capacitor"):
        cls_low = f"{raw.get('component_class', '')} {part_name} {role}".lower()
        if "resistor" in cls_low or "widerstand" in cls_low:
            p_kind = "resistor"
        elif "capacitor" in cls_low or "mlcc" in cls_low or "kondensator" in cls_low:
            p_kind = "capacitor"
        else:
            p_kind = ""

    raw_bbox = raw.get("bbox")
    if isinstance(raw_bbox, dict):
        box = PcbNormalizedBox(
            xmin=raw_bbox.get("xmin", 0.12),
            ymin=raw_bbox.get("ymin", 0.12),
            xmax=raw_bbox.get("xmax", 0.28),
            ymax=raw_bbox.get("ymax", 0.28),
        ).normalized_dict()
    elif all(k in raw for k in ("xmin", "ymin", "xmax", "ymax")):
        box = PcbNormalizedBox(
            xmin=raw.get("xmin", 0.12),
            ymin=raw.get("ymin", 0.12),
            xmax=raw.get("xmax", 0.28),
            ymax=raw.get("ymax", 0.28),
        ).normalized_dict()
    else:
        col = (idx - 1) % 3
        row = (idx - 1) // 3
        x0 = min(0.74, 0.12 + col * 0.28)
        y0 = min(0.76, 0.14 + row * 0.22)
        box = PcbNormalizedBox(xmin=x0, ymin=y0, xmax=x0 + 0.20, ymax=y0 + 0.15).normalized_dict()

    try:
        conf = max(0.0, min(1.0, round(float(raw.get("confidence", 0.9)), 3)))
    except (TypeError, ValueError):
        conf = 0.9

    matched_item_id = raw.get("matched_item_id")
    if isinstance(matched_item_id, str) and matched_item_id.isdigit():
        matched_item_id = int(matched_item_id)
    elif not isinstance(matched_item_id, int):
        matched_item_id = None

    return {
        "id": comp_id,
        "designator": designator,
        "part_name": part_name,
        "mpn": mpn,
        "package": package,
        "value": value,
        "role": role,
        "ocr_text": ocr_text,
        "passive_kind": p_kind,
        "box_kind": box_kind,
        "query": query,
        "confidence": conf,
        "bbox": box,
        "measured_voltage": measured_voltage,
        "measured_resistance": measured_resistance,
        "signal_note": signal_note,
        "status": status,
        "notes": notes,
        "datasheet_url": datasheet_url,
        "matched_item_id": matched_item_id,
    }


def _normalize_silkscreen_dict(raw: dict[str, Any], idx: int) -> dict[str, Any]:
    marker_id = str(raw.get("id") or f"silk-{idx}").strip()
    raw_lbl = str(raw.get("label") or "").strip()[:64]
    if not raw_lbl or "?" in raw_lbl or raw_lbl.upper() in {"UNKNOWN", "N/A", "NONE"}:
        label = f"TP{idx}"
    else:
        label = raw_lbl
    kind = normalize_silkscreen_kind(raw.get("kind"), label=label)
    if all(k in raw for k in ("xmin", "ymin", "xmax", "ymax")):
        box = PcbNormalizedBox(
            xmin=raw.get("xmin", 0.08),
            ymin=raw.get("ymin", 0.10),
            xmax=raw.get("xmax", 0.18),
            ymax=raw.get("ymax", 0.16),
        ).normalized_dict()
    elif "x" in raw and "y" in raw:
        cx = max(0.04, min(0.96, float(raw.get("x") or 0.5)))
        cy = max(0.04, min(0.96, float(raw.get("y") or 0.5)))
        box = PcbNormalizedBox(
            xmin=max(0.0, cx - 0.05),
            ymin=max(0.0, cy - 0.03),
            xmax=min(1.0, cx + 0.05),
            ymax=min(1.0, cy + 0.03),
        ).normalized_dict()
    else:
        y0 = min(0.88, 0.12 + ((idx - 1) % 8) * 0.09)
        x0 = 0.06 if idx % 2 == 1 else 0.82
        box = PcbNormalizedBox(xmin=x0, ymin=y0, xmax=x0 + 0.12, ymax=y0 + 0.06).normalized_dict()

    cx = round((box["xmin"] + box["xmax"]) / 2.0, 4)
    cy = round((box["ymin"] + box["ymax"]) / 2.0, 4)
    return {
        "id": marker_id,
        "label": label,
        "kind": kind,
        "xmin": box["xmin"],
        "ymin": box["ymin"],
        "xmax": box["xmax"],
        "ymax": box["ymax"],
        "x": cx,
        "y": cy,
        "notes": str(raw.get("notes") or "").strip()[:300],
    }


def extract_offline_pcb_analysis(board_query: str) -> tuple[str, str | None, str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministic offline board decomposition (components + bounding boxes + silkscreen jump-marks)."""
    q_clean = (board_query or "").strip()
    q_low = q_clean.lower()

    for keywords, title, rev, summary, comps, silks in _OFFLINE_BOARD_PROFILES:
        if any(kw in q_low for kw in keywords):
            norm_comps = [_normalize_component_dict(dict(c), i) for i, c in enumerate(comps, start=1)]
            norm_silks = [_normalize_silkscreen_dict(dict(s), i) for i, s in enumerate(silks, start=1)]
            return title, rev, summary, norm_comps, norm_silks

    extracted: list[dict[str, Any]] = []
    seen: set[str] = set()

    for idx, match in enumerate(_TOKEN_MPN_RE.finditer(q_clean), start=1):
        mpn = match.group(1).strip("-.")
        if mpn.upper() in ("PCB", "SMD", "THT", "USB", "LED", "DIP", "QFN", "SOT", "SOIC", "BOOT", "GND", "VCC"):
            continue
        if mpn.lower() in seen:
            continue
        seen.add(mpn.lower())
        role = (
            "Voltage Regulator"
            if any(p in mpn.upper() for p in ("1117", "7805", "2596", "1584", "6211"))
            else (
                "USB / Interface IC"
                if any(p in mpn.upper() for p in ("CH340", "CP210", "FT232", "MAX232"))
                else "Integrated Circuit / Semiconductor"
            )
        )
        extracted.append(
            {
                "designator": f"U{idx}",
                "part_name": mpn,
                "mpn": mpn,
                "ocr_text": mpn,
                "role": role,
                "package": "SMD / THT",
                "query": mpn,
            }
        )

    for r_m in re.finditer(r"\b(\d+(?:[.,]\d+)?\s*(?:kΩ|kohm|k|MΩ|M|Ω|R)|\d+[kKR]\d+)\b", q_clean):
        tok = r_m.group(1).strip()
        key = f"r:{tok.lower()}"
        if key in seen:
            continue
        seen.add(key)
        extracted.append(
            {
                "designator": f"R{len(extracted) + 1}",
                "part_name": f"{tok} Resistor",
                "role": "Passive Resistor",
                "package": "SMD",
                "value": tok,
                "query": tok,
                "passive_kind": "resistor",
            }
        )

    for c_m in re.finditer(r"\b(\d+(?:[.,]\d+)?\s*(?:pF|nF|uF|µF)|\d+[pnuµ]\d+)\b", q_clean, re.IGNORECASE):
        tok = c_m.group(1).strip()
        key = f"c:{tok.lower()}"
        if key in seen:
            continue
        seen.add(key)
        extracted.append(
            {
                "designator": f"C{len(extracted) + 1}",
                "part_name": f"{tok} Capacitor",
                "role": "Decoupling / Filter Capacitor",
                "package": "SMD",
                "value": tok,
                "query": tok,
                "passive_kind": "capacitor",
            }
        )

    silkscreens: list[dict[str, Any]] = []
    seen_silk: set[str] = set()
    detected_rev: str | None = None
    for s_m in _SILKSCREEN_TOKEN_RE.finditer(q_clean):
        lbl = s_m.group(1).strip().upper()
        if lbl in seen_silk:
            continue
        seen_silk.add(lbl)
        kind = normalize_silkscreen_kind(None, label=lbl)
        if kind == "revision" and detected_rev is None:
            detected_rev = lbl
        silkscreens.append({"label": lbl, "kind": kind})

    if not silkscreens:
        silkscreens = [
            {"label": "VCC", "kind": "power", "xmin": 0.07, "ymin": 0.16, "xmax": 0.17, "ymax": 0.22},
            {"label": "GND", "kind": "power", "xmin": 0.07, "ymin": 0.78, "xmax": 0.17, "ymax": 0.84},
            {"label": "TP1", "kind": "test_point", "xmin": 0.80, "ymin": 0.20, "xmax": 0.90, "ymax": 0.26},
        ]

    title = q_clean if q_clean else "Custom PCB Assembly"
    summary = "Offline board decomposition with component cross-check and silkscreen jump-marks."
    norm_comps = [_normalize_component_dict(c, i) for i, c in enumerate(extracted, start=1)]
    norm_silks = [_normalize_silkscreen_dict(s, i) for i, s in enumerate(silkscreens, start=1)]
    return title, detected_rev, summary, norm_comps, norm_silks


class PcbInspectorService:
    """PCB Inspector v2: Vision-LLM board analysis, silkscreen jump-marks, manual trace overlays & stock sync."""

    @staticmethod
    def _active_session_key(user_id: int) -> str:
        eff_uid = user_id if user_id > 0 else 1
        return f"pcb_inspector.active_session.{eff_uid}"

    @classmethod
    async def set_active_session(
        cls,
        session: AsyncSession,
        user_id: int,
        analysis_id: int | None,
        viewport_state: dict[str, Any] | None = None,
        *,
        only_if_active: bool = False,
    ) -> None:
        if user_id < 0:
            return
        eff_uid = user_id if user_id > 0 else 1
        updated_by = user_id if user_id > 0 else None
        key = cls._active_session_key(eff_uid)

        if analysis_id is None:
            await session.execute(delete(SystemSetting).where(SystemSetting.key == key))
            await session.commit()
            return

        cur_val = (
            await session.execute(select(SystemSetting.value_json).where(SystemSetting.key == key))
        ).scalar_one_or_none()

        if only_if_active:
            if not isinstance(cur_val, dict) or cur_val.get("analysis_id") != int(analysis_id):
                return

        keep_vp: dict[str, Any] | None = viewport_state
        if (
            keep_vp is None
            and isinstance(cur_val, dict)
            and cur_val.get("analysis_id") == int(analysis_id)
        ):
            prev_vp = cur_val.get("viewport_state")
            if isinstance(prev_vp, dict):
                keep_vp = prev_vp

        now = utcnow()
        payload: dict[str, Any] = {
            "analysis_id": int(analysis_id),
            "viewport_state": keep_vp or {},
            "updated_at": now.isoformat(),
        }

        if only_if_active:
            await session.execute(
                update(SystemSetting)
                .where(SystemSetting.key == key)
                .values(
                    value_json=payload,
                    is_secret=False,
                    updated_by_user_id=updated_by,
                    updated_at=now,
                )
            )
            await session.commit()
            return

        stmt = sqlite_insert(SystemSetting).values(
            key=key,
            value_json=payload,
            is_secret=False,
            updated_by_user_id=updated_by,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[SystemSetting.key],
            set_={
                "value_json": payload,
                "is_secret": False,
                "updated_by_user_id": updated_by,
                "updated_at": now,
            },
        )
        await session.execute(stmt)
        await session.commit()

    @classmethod
    async def clear_active_session(cls, session: AsyncSession, user_id: int) -> None:
        await cls.set_active_session(session, user_id, None)

    @classmethod
    async def get_active_session_state(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
    ) -> tuple[PcbAnalysis | None, dict[str, Any]]:
        if current_user.role.name == "guest":
            return None, {}
        eff_uid = current_user.id if current_user.id > 0 else 1
        key = cls._active_session_key(eff_uid)
        cur_val = (
            await session.execute(select(SystemSetting.value_json).where(SystemSetting.key == key))
        ).scalar_one_or_none()
        if not isinstance(cur_val, dict):
            return None, {}
        raw_aid = cur_val.get("analysis_id")
        if not isinstance(raw_aid, int):
            return None, {}
        rec = await session.get(PcbAnalysis, raw_aid)
        if rec is None or not await cls.can_view_analysis(session, rec, current_user):
            await session.execute(delete(SystemSetting).where(SystemSetting.key == key))
            await session.commit()
            return None, {}
        vp = cur_val.get("viewport_state")
        return rec, (vp if isinstance(vp, dict) else {})

    @staticmethod
    def _crop_board_roi_jpeg(full_image_bytes: bytes, roi: dict[str, float]) -> bytes:
        with Image.open(io.BytesIO(full_image_bytes)) as raw_img:
            transposed = ImageOps.exif_transpose(raw_img)
            rgb = transposed.convert("RGB")
            iw, ih = rgb.size
            left = max(0, min(iw - 2, int(round(roi["x"] * iw))))
            top = max(0, min(ih - 2, int(round(roi["y"] * ih))))
            right = max(left + 2, min(iw, int(round((roi["x"] + roi["w"]) * iw))))
            bottom = max(top + 2, min(ih, int(round((roi["y"] + roi["h"]) * ih))))
            cropped = rgb.crop((left, top, right, bottom))
            cw, ch = cropped.size
            max_edge = max(cw, ch)
            if max_edge > ImageService.MAX_EDGE_PX:
                scale = ImageService.MAX_EDGE_PX / float(max_edge)
                cropped = cropped.resize(
                    (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))),
                    Image.Resampling.LANCZOS,
                )
            out = io.BytesIO()
            cropped.save(out, format="JPEG", quality=92, optimize=True)
            return out.getvalue()

    @classmethod
    async def _try_vision_llm_roi_analysis(
        cls,
        session: AsyncSession,
        *,
        board_query: str,
        crop_bytes: bytes | None,
        roi: dict[str, float],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
        if not crop_bytes:
            return None
        try:
            llm_cfg = await SettingsService.get_effective_llm_config(session)
            if (
                llm_cfg.provider == "openai_compatible"
                and "localhost:1234" in (llm_cfg.base_url or "")
                and (llm_cfg.api_key in ("", "not-needed"))
            ):
                return None

            compressed = ImageService.normalize_and_compress(
                crop_bytes,
                max_edge=ImageService.MAX_EDGE_PX,
                quality=92,
            )
            user_prompt = (
                f"Zoomed-in PCB region ROI (x={roi['x']:.3f}, y={roi['y']:.3f}, w={roi['w']:.3f}, h={roi['h']:.3f}). "
                f"Board context: {board_query or 'High-resolution PCB micro-inspection'}.\n"
                "Identify missed test points (TP1, GND Pad, 3V3 Pad), small SMD passives/LEDs/fuses/ICs, and silkscreen markings inside this crop. "
                "Do NOT use generic 'F?' or 'C?' placeholders; use concrete types or nearby silkscreen labels. "
                "Return [0.0..1.0] bounding boxes relative to this cropped image."
            )
            raw_json = await LLMService.call_structured_json(
                session,
                system_prompt=PCB_ROI_VISION_SYSTEM_PROMPT,
                user_text=user_prompt,
                openai_schema=_build_pcb_openai_schema(),
                gemini_schema=_build_pcb_gemini_schema(),
                schema_name="BeakerPcbRoiInspection",
                tail_instruction=(
                    "Output strictly valid raw JSON with keys `board_title`, `board_revision`, `board_summary`, "
                    "`components`, and `silkscreen_markers` (coordinates normalized [0..1] to this cropped image)."
                ),
                image_bytes=compressed.jpeg_bytes,
                mime_type=compressed.mime_type,
                job_id=f"pcb-roi-{uuid.uuid4().hex[:10]}",
            )
            parsed = PcbVisionAnalysisSchema.model_validate(raw_json)
            if not parsed.components and not parsed.silkscreen_markers:
                return None
            return (
                [c.model_dump() for c in parsed.components],
                [s.model_dump() for s in parsed.silkscreen_markers],
            )
        except Exception:
            return None

    @staticmethod
    def _extract_offline_roi_candidates(
        existing_comps: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        tp_num = 1
        used_des = {str(c.get("designator") or "").strip().upper() for c in existing_comps}
        while f"TP{tp_num}" in used_des:
            tp_num += 1
        c_num = 10
        while f"C{c_num}" in used_des:
            c_num += 1
        local_comps = [
            {
                "ocr_text": f"TP{tp_num}",
                "designator": f"TP{tp_num}",
                "part_name": f"Probe Testpad TP{tp_num}",
                "mpn": None,
                "package": "SMD-PAD",
                "value": None,
                "role": "Diagnostic Test Point",
                "component_class": "test_point",
                "box_kind": "test_point",
                "xmin": 0.22,
                "ymin": 0.26,
                "xmax": 0.36,
                "ymax": 0.40,
                "confidence": 0.94,
            },
            {
                "ocr_text": "104",
                "designator": f"C{c_num}",
                "part_name": "100nF Decoupling MLCC",
                "mpn": "100nF",
                "package": "0603",
                "value": "100nF",
                "role": "Local Rail Decoupling Capacitor",
                "component_class": "capacitor",
                "xmin": 0.56,
                "ymin": 0.48,
                "xmax": 0.74,
                "ymax": 0.62,
                "confidence": 0.91,
            },
        ]
        local_silks = [
            {
                "label": f"TP{tp_num}",
                "kind": "test_point",
                "xmin": 0.20,
                "ymin": 0.18,
                "xmax": 0.38,
                "ymax": 0.26,
            }
        ]
        return local_comps, local_silks

    @classmethod
    async def analyze_region(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        req: PcbRegionAnalyzeRequest,
    ) -> dict[str, Any]:
        roi = req.roi.normalized_roi()
        rec: PcbAnalysis | None = None
        can_edit_rec = current_user.role.name != "guest"

        if req.analysis_id is not None:
            rec = await session.get(PcbAnalysis, req.analysis_id)
            if rec is None:
                raise LookupError(f"PCB analysis {req.analysis_id} not found")
            if not await cls.can_view_analysis(session, rec, current_user):
                raise PermissionError("Insufficient permissions to view this PCB analysis.")
            can_edit_rec = await cls.can_edit_analysis(session, rec, current_user)

        raw_existing_comps = (
            req.existing_components
            if req.existing_components is not None
            else (list(rec.components_json or []) if rec is not None else [])
        )
        raw_existing_silks = (
            req.existing_silkscreen_markers
            if req.existing_silkscreen_markers is not None
            else (list(rec.silkscreen_markers_json or []) if rec is not None else [])
        )

        used_des: set[str] = set()
        existing_comps = [
            _normalize_component_dict(c, idx, used_designators=used_des)
            for idx, c in enumerate(raw_existing_comps, start=1)
            if isinstance(c, dict)
        ]
        existing_silks = [
            _normalize_silkscreen_dict(s, idx)
            for idx, s in enumerate(raw_existing_silks, start=1)
            if isinstance(s, dict)
        ]

        full_bytes: bytes | None = None
        eff_img_path = (req.image_path or "").strip() or (rec.image_path if rec and rec.image_path else "")
        if eff_img_path:
            local_file = ImageService.resolve_upload_url(eff_img_path)
            if local_file is not None and local_file.is_file():
                full_bytes = local_file.read_bytes()
        if full_bytes is None and req.image_data_url:
            full_bytes = ImageService.decode_data_url(req.image_data_url)

        crop_bytes: bytes | None = None
        if full_bytes is not None:
            crop_bytes = cls._crop_board_roi_jpeg(full_bytes, roi)
        elif req.crop_data_url:
            crop_bytes = ImageService.decode_data_url(req.crop_data_url)

        board_hint = (req.board_query or (rec.title if rec else "") or "").strip()
        if crop_bytes is None and not board_hint:
            raise ValueError("Provide a PCB photo or ROI crop to analyze the zoomed region.")

        source = "offline_roi"
        vision_roi = await cls._try_vision_llm_roi_analysis(
            session,
            board_query=board_hint,
            crop_bytes=crop_bytes,
            roi=roi,
        )
        if vision_roi is not None:
            local_raw_comps, local_raw_silks = vision_roi
            source = "vision_llm_roi"
        else:
            local_raw_comps, local_raw_silks = cls._extract_offline_roi_candidates(existing_comps)

        added_comps: list[dict[str, Any]] = []
        merged_comps = list(existing_comps)

        for raw_c in local_raw_comps:
            if not isinstance(raw_c, dict):
                continue
            local_bbox = raw_c.get("bbox") if isinstance(raw_c.get("bbox"), dict) else raw_c
            global_bbox = transform_roi_bbox_to_board(local_bbox, roi)

            raw_cand_des = str(raw_c.get("designator") or "").strip().upper()
            raw_cand_ocr = str(raw_c.get("ocr_text") or "").strip().upper()
            is_dup = False
            for ex in merged_comps:
                ex_box = ex.get("bbox") or {}
                if _bbox_iou(global_bbox, ex_box) > PCB_ROI_DEDUP_IOU_THRESHOLD:
                    is_dup = True
                    break
                dist = _bbox_center_dist(global_bbox, ex_box)
                ex_des = str(ex.get("designator") or "").strip().upper()
                ex_ocr = str(ex.get("ocr_text") or "").strip().upper()
                if (
                    raw_cand_des
                    and not _is_generic_designator_placeholder(raw_cand_des)
                    and raw_cand_des == ex_des
                    and dist < 0.05
                ):
                    is_dup = True
                    break
                if raw_cand_ocr and "?" not in raw_cand_ocr and raw_cand_ocr == ex_ocr and dist < 0.035:
                    is_dup = True
                    break

            if not is_dup:
                cand_raw = {
                    **raw_c,
                    "id": f"comp-roi-{uuid.uuid4().hex[:8]}",
                    "bbox": global_bbox,
                }
                norm_cand = _normalize_component_dict(
                    cand_raw,
                    len(merged_comps) + 1,
                    used_designators=used_des,
                )
                merged_comps.append(norm_cand)
                added_comps.append(norm_cand)

        added_silks: list[dict[str, Any]] = []
        merged_silks = list(existing_silks)

        for raw_s in local_raw_silks:
            if not isinstance(raw_s, dict):
                continue
            global_s_box = transform_roi_bbox_to_board(raw_s, roi)
            cand_s_raw = {
                **raw_s,
                "id": f"silk-roi-{uuid.uuid4().hex[:8]}",
                **global_s_box,
            }
            norm_s = _normalize_silkscreen_dict(cand_s_raw, len(merged_silks) + 1)
            cand_lbl = norm_s["label"].strip().upper()
            s_box = {
                "xmin": norm_s["xmin"],
                "ymin": norm_s["ymin"],
                "xmax": norm_s["xmax"],
                "ymax": norm_s["ymax"],
            }
            is_s_dup = False
            for ex_s in merged_silks:
                ex_s_box = {
                    "xmin": ex_s.get("xmin", 0.0),
                    "ymin": ex_s.get("ymin", 0.0),
                    "xmax": ex_s.get("xmax", 0.1),
                    "ymax": ex_s.get("ymax", 0.1),
                }
                if _bbox_iou(s_box, ex_s_box) > PCB_ROI_DEDUP_IOU_THRESHOLD:
                    is_s_dup = True
                    break
                if cand_lbl == str(ex_s.get("label") or "").strip().upper() and _bbox_center_dist(s_box, ex_s_box) < 0.05:
                    is_s_dup = True
                    break
            if not is_s_dup:
                merged_silks.append(norm_s)
                added_silks.append(norm_s)

        enriched_merged, in_stock_count = await cls.enrich_components_with_inventory(session, merged_comps)
        added_ids = {c["id"] for c in added_comps}
        enriched_added = [c for c in enriched_merged if c.get("id") in added_ids]

        if rec is not None and can_edit_rec and current_user.role.name != "guest":
            rec.components_json = [
                _normalize_component_dict(c, idx)
                for idx, c in enumerate(enriched_merged, start=1)
            ]
            rec.silkscreen_markers_json = merged_silks
            rec.updated_at = utcnow()
            session.add(rec)
            await session.commit()
            await session.refresh(rec)

        return {
            "analysis_id": rec.id if rec is not None else req.analysis_id,
            "roi": roi,
            "analysis_source": source,
            "added_components": enriched_added,
            "added_silkscreen_markers": added_silks,
            "added_count": len(enriched_added) + len(added_silks),
            "components": enriched_merged,
            "silkscreen_markers": merged_silks,
            "in_stock_count": in_stock_count,
            "missing_count": max(0, len(enriched_merged) - in_stock_count),
        }

    @staticmethod
    async def can_view_analysis(
        session: AsyncSession,
        analysis: PcbAnalysis,
        current_user: CurrentUserContext,
    ) -> bool:
        if not current_user.has_permission("item:read"):
            return False
        if current_user.has_permission("system:admin"):
            return True
        if current_user.id > 0 and analysis.owner_user_id == current_user.id and current_user.role.name != "guest":
            return True
        if analysis.project_id is not None:
            project = await ProjectService.get_project(session, analysis.project_id)
            if project is not None and await ProjectService.can_view_project(session, project, current_user):
                return True
        return False

    @staticmethod
    async def can_edit_analysis(
        session: AsyncSession,
        analysis: PcbAnalysis,
        current_user: CurrentUserContext,
    ) -> bool:
        if current_user.role.name == "guest":
            return False
        if current_user.has_permission("system:admin"):
            return True
        if current_user.id > 0 and analysis.owner_user_id == current_user.id:
            return current_user.has_any_permission("item:read", "item:update", "project:use")
        if analysis.project_id is not None:
            project = await ProjectService.get_project(session, analysis.project_id)
            if project is not None and await ProjectService.can_edit_project(session, project, current_user):
                return True
        return False

    @staticmethod
    async def enrich_components_with_inventory(
        session: AsyncSession,
        raw_components: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Cross-check detected PCB components against local inventory stock & Pick-by-Light hardware."""
        stocked_resistors = await ESeriesStockService.list_in_stock_passives(session, "resistor")
        stocked_capacitors = await ESeriesStockService.list_in_stock_passives(session, "capacitor")

        all_items = list(
            (await session.execute(select(Item).where(Item.plugin_type == "electronics")))
            .scalars()
            .all()
        )
        items_by_id = {it.id: it for it in all_items if it.id is not None}
        stock_rows = (
            await session.execute(
                select(ItemStock, StorageLocation)
                .join(StorageLocation, StorageLocation.id == ItemStock.storage_location_id)
                .where(ItemStock.quantity > 0)
            )
        ).all()
        stocks_by_item: dict[int, list[tuple[ItemStock, StorageLocation]]] = {}
        for st, loc in stock_rows:
            stocks_by_item.setdefault(st.item_id, []).append((st, loc))

        from app.services.datasheet_provider import local_datasheet_available

        hw_cfg = await LocationHardwareService.get_effective_config(session)
        enriched: list[dict[str, Any]] = []
        in_stock_total = 0

        def _build_stock_dict(item: Item) -> dict[str, Any] | None:
            if item.id is None:
                return None
            item_stocks = stocks_by_item.get(item.id, [])
            qty = sum(float(s.quantity or 0.0) for s, _ in item_stocks) + max(
                0.0, float(item.unassigned_quantity or 0.0)
            )
            loc_obj = item_stocks[0][1] if item_stocks else None
            loc_id = loc_obj.id if loc_obj is not None else None
            loc_name = loc_obj.name if loc_obj is not None else "Unassigned"
            has_pbl = (
                loc_obj is not None
                and LocationHardwareService.resolve_target(loc_obj, hw_cfg) is not None
            )
            attrs = item.attributes or {}
            ds_url = str(attrs.get("datasheet_url") or "").strip() or (
                item.attachments[0] if item.attachments else None
            )
            return {
                "item_id": item.id,
                "code": item.code or f"ITM-{item.id}",
                "name": item.name,
                "total_quantity": qty,
                "unit": item.unit or "pcs",
                "location_id": loc_id,
                "location_name": loc_name,
                "has_pick_by_light": has_pbl,
                "datasheet_url": ds_url,
                "datasheet_local": (
                    attrs.get("datasheet_local") if local_datasheet_available(attrs) else None
                ),
                "datasheet_lang": attrs.get("datasheet_lang") or None,
            }

        for idx, raw_comp in enumerate(raw_components, start=1):
            comp = _normalize_component_dict(raw_comp, idx)
            p_kind = comp.get("passive_kind", "")
            q_tok = str(comp.get("query") or comp.get("mpn") or comp.get("value") or comp.get("part_name") or "").strip()
            matched_stock: dict[str, Any] | None = None

            explicit_id = comp.get("matched_item_id")
            if isinstance(explicit_id, int) and explicit_id in items_by_id:
                candidate = _build_stock_dict(items_by_id[explicit_id])
                if candidate is not None:
                    matched_stock = candidate

            if matched_stock is None and p_kind in ("resistor", "capacitor") and q_tok:
                parse_k = "resistance" if p_kind == "resistor" else "capacitance"
                target_val = ESeriesStockService.parse_engineering_value(q_tok, kind=parse_k)
                pool = stocked_resistors if p_kind == "resistor" else stocked_capacitors
                if target_val:
                    hits = ESeriesStockService.find_matching_stock(pool, target_val, rel_tolerance=0.05)
                    if hits and hits[0].item_id in items_by_id:
                        matched_stock = _build_stock_dict(items_by_id[hits[0].item_id])
                    elif hits:
                        matched_stock = hits[0].to_dict()

            if matched_stock is None and q_tok:
                q_low = q_tok.lower()
                mpn_tok = str(comp.get("mpn") or "").strip().lower()
                for item in all_items:
                    if item.id is None:
                        continue
                    candidate = _build_stock_dict(item)
                    if candidate is None or float(candidate["total_quantity"]) <= 0:
                        continue
                    attrs = item.attributes or {}
                    item_mpn = str(attrs.get("mpn") or "").lower()
                    item_name = (item.name or "").lower()
                    if (
                        (mpn_tok and (mpn_tok in item_mpn or mpn_tok in item_name))
                        or q_low in item_mpn
                        or q_low in item_name
                        or (item_mpn and len(item_mpn) >= 4 and item_mpn in q_low)
                    ):
                        matched_stock = candidate
                        break

            is_stocked = bool(matched_stock and float(matched_stock.get("total_quantity") or 0.0) > 0)
            if is_stocked:
                in_stock_total += 1
            if matched_stock and not comp.get("datasheet_url") and matched_stock.get("datasheet_url"):
                comp["datasheet_url"] = matched_stock["datasheet_url"]

            comp["in_stock"] = is_stocked
            comp["stock"] = matched_stock
            enriched.append(comp)

        return enriched, in_stock_total

    @classmethod
    async def _try_vision_llm_board_analysis(
        cls,
        session: AsyncSession,
        *,
        board_query: str,
        image_bytes: bytes | None,
    ) -> tuple[str, str | None, str, list[dict[str, Any]], list[dict[str, Any]]] | None:
        if not image_bytes:
            return None
        try:
            llm_cfg = await SettingsService.get_effective_llm_config(session)
            if (
                llm_cfg.provider == "openai_compatible"
                and "localhost:1234" in (llm_cfg.base_url or "")
                and (llm_cfg.api_key in ("", "not-needed"))
            ):
                return None

            compressed = ImageService.normalize_and_compress(
                image_bytes,
                max_edge=ImageService.MAX_EDGE_PX,
                quality=ImageService.JPEG_QUALITY,
            )
            user_prompt = (
                f"Board hint / context from user: {board_query or 'Full PCB visual inspection'}.\n"
                "Detect onboard components with bounding boxes AND board silkscreen/pinout/revision labels with bounding boxes."
            )
            raw_json = await LLMService.call_structured_json(
                session,
                system_prompt=PCB_VISION_SYSTEM_PROMPT,
                user_text=user_prompt,
                openai_schema=_build_pcb_openai_schema(),
                gemini_schema=_build_pcb_gemini_schema(),
                schema_name="BeakerPcbBoardInspection",
                tail_instruction=(
                    "Output strictly valid raw JSON with keys `board_title`, `board_revision`, `board_summary`, "
                    "`components` (with `ocr_text` first in each item), and `silkscreen_markers`, without markdown fences."
                ),
                image_bytes=compressed.jpeg_bytes,
                mime_type=compressed.mime_type,
                job_id=f"pcb-{uuid.uuid4().hex[:10]}",
            )
            parsed = PcbVisionAnalysisSchema.model_validate(raw_json)
            if not parsed.components and not parsed.silkscreen_markers:
                return None

            board_used_des: set[str] = set()
            comps = [
                _normalize_component_dict(c.model_dump(), idx, used_designators=board_used_des)
                for idx, c in enumerate(parsed.components, start=1)
            ]
            silks = [
                _normalize_silkscreen_dict(s.model_dump(), idx)
                for idx, s in enumerate(parsed.silkscreen_markers, start=1)
            ]
            title = (parsed.board_title or board_query or "AI-Inspected PCB").strip()[:200]
            rev = (parsed.board_revision or "").strip()[:80] or None
            summary = (parsed.board_summary or "").strip()[:2000]
            return title, rev, summary, comps, silks
        except Exception:
            return None

    @staticmethod
    def save_pcb_photo(raw_bytes: bytes) -> str:
        """Normalize orientation, save high-res 3200px JPEG under uploads_dir, and return `/uploads/pcb_*.jpg`."""
        processed = ImageService.normalize_and_compress(
            raw_bytes,
            max_edge=ImageService.MAX_PREVIEW_EDGE_PX,
            quality=ImageService.PREVIEW_JPEG_QUALITY,
        )
        settings = get_settings()
        settings.uploads_dir.mkdir(parents=True, exist_ok=True)
        filename = f"pcb_{uuid.uuid4().hex[:14]}.jpg"
        (settings.uploads_dir / filename).write_bytes(processed.jpeg_bytes)
        return f"/uploads/{filename}"

    @classmethod
    async def analyze_board(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        board_query: str = "",
        image_bytes: bytes | None = None,
        existing_image_path: str | None = None,
        project_id: int | None = None,
        item_id: int | None = None,
        auto_save: bool = True,
    ) -> dict[str, Any]:
        saved_image_path = existing_image_path
        eff_bytes = image_bytes

        if eff_bytes:
            saved_image_path = cls.save_pcb_photo(eff_bytes)
        elif not saved_image_path and item_id is not None:
            linked_item = await session.get(Item, item_id)
            if linked_item is not None and linked_item.image_path:
                saved_image_path = linked_item.image_path
                if not board_query:
                    board_query = linked_item.name

        if not eff_bytes and saved_image_path:
            local_file = ImageService.resolve_upload_url(saved_image_path)
            if local_file is not None:
                eff_bytes = local_file.read_bytes()

        if not (board_query or "").strip() and not eff_bytes:
            raise ValueError(
                "Upload or capture a PCB photo, or enter a board model / IC markings (e.g. 'ESP32-DevKitC')."
            )

        analysis_source = "offline_profile"
        vision_res = await cls._try_vision_llm_board_analysis(
            session,
            board_query=board_query,
            image_bytes=eff_bytes,
        )
        if vision_res is not None:
            board_title, board_revision, board_summary, raw_comps, silkscreens = vision_res
            analysis_source = "vision_llm"
        else:
            board_title, board_revision, board_summary, raw_comps, silkscreens = extract_offline_pcb_analysis(
                board_query
            )

        enriched_comps, in_stock_count = await cls.enrich_components_with_inventory(session, raw_comps)

        saved_id: int | None = None
        if auto_save and current_user.role.name != "guest":
            req = PcbAnalysisSaveRequest(
                title=board_title,
                board_revision=board_revision,
                board_summary=board_summary,
                project_id=project_id,
                item_id=item_id,
                image_path=saved_image_path,
                components=enriched_comps,
                silkscreen_markers=silkscreens,
                trace_overlays=[],
                notes_md="",
                analysis_source=analysis_source,
            )
            saved_rec = await cls.save_analysis(session, current_user=current_user, payload=req)
            saved_id = saved_rec.id

        return {
            "id": saved_id,
            "title": board_title,
            "board_title": board_title,
            "board_revision": board_revision,
            "board_summary": board_summary,
            "project_id": project_id,
            "item_id": item_id,
            "image_path": saved_image_path,
            "analysis_source": analysis_source,
            "subcomponents_count": len(enriched_comps),
            "in_stock_count": in_stock_count,
            "missing_count": max(0, len(enriched_comps) - in_stock_count),
            "components": enriched_comps,
            "subcomponents": enriched_comps,
            "silkscreen_markers": silkscreens,
            "trace_overlays": [],
            "notes_md": "",
        }

    @classmethod
    async def serialize_analysis(
        cls,
        session: AsyncSession,
        analysis: PcbAnalysis,
    ) -> dict[str, Any]:
        enriched_comps, in_stock_count = await cls.enrich_components_with_inventory(
            session, list(analysis.components_json or [])
        )
        silks = [
            _normalize_silkscreen_dict(s, idx)
            for idx, s in enumerate(analysis.silkscreen_markers_json or [], start=1)
            if isinstance(s, dict)
        ]
        traces = []
        for idx, t_raw in enumerate(analysis.trace_overlays_json or [], start=1):
            if isinstance(t_raw, dict):
                validated = PcbTraceOverlay.model_validate(
                    {**t_raw, "id": t_raw.get("id") or f"trace-{idx}"}
                )
                traces.append(validated.model_dump())

        return {
            "id": analysis.id,
            "title": analysis.title,
            "board_title": analysis.title,
            "board_revision": analysis.board_revision,
            "board_summary": analysis.board_summary or "",
            "owner_user_id": analysis.owner_user_id,
            "project_id": analysis.project_id,
            "item_id": analysis.item_id,
            "image_path": analysis.image_path,
            "analysis_source": analysis.analysis_source,
            "subcomponents_count": len(enriched_comps),
            "in_stock_count": in_stock_count,
            "missing_count": max(0, len(enriched_comps) - in_stock_count),
            "components": enriched_comps,
            "subcomponents": enriched_comps,
            "silkscreen_markers": silks,
            "trace_overlays": traces,
            "notes_md": analysis.notes_md or "",
            "created_at": analysis.created_at.isoformat() if analysis.created_at else None,
            "updated_at": analysis.updated_at.isoformat() if analysis.updated_at else None,
        }

    @classmethod
    async def list_visible_analyses(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        project_id: int | None = None,
        item_id: int | None = None,
        limit: int = 50,
    ) -> list[PcbAnalysis]:
        stmt = select(PcbAnalysis).order_by(PcbAnalysis.updated_at.desc(), PcbAnalysis.id.desc())
        if project_id is not None:
            stmt = stmt.where(PcbAnalysis.project_id == project_id)
        if item_id is not None:
            stmt = stmt.where(PcbAnalysis.item_id == item_id)
        rows = list((await session.execute(stmt)).scalars().all())
        visible: list[PcbAnalysis] = []
        for row in rows:
            if await cls.can_view_analysis(session, row, current_user):
                visible.append(row)
                if len(visible) >= limit:
                    break
        return visible

    @classmethod
    async def save_analysis(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        payload: PcbAnalysisSaveRequest,
        analysis_id: int | None = None,
    ) -> PcbAnalysis:
        if current_user.role.name == "guest":
            raise PermissionError("Guest users cannot save PCB analyses.")

        if payload.project_id is not None:
            project = await ProjectService.get_project(session, payload.project_id)
            if project is None:
                raise ValueError(f"Project {payload.project_id} not found")
            if not await ProjectService.can_edit_project(session, project, current_user):
                raise PermissionError("Missing required permission: project:collaborator")

        if payload.item_id is not None:
            if await session.get(Item, payload.item_id) is None:
                raise ValueError(f"Item {payload.item_id} not found")

        clean_comps = [
            _normalize_component_dict(c, idx)
            for idx, c in enumerate(payload.components or [], start=1)
            if isinstance(c, dict)
        ]
        clean_silks = [
            _normalize_silkscreen_dict(s, idx)
            for idx, s in enumerate(payload.silkscreen_markers or [], start=1)
            if isinstance(s, dict)
        ]
        clean_traces = [t.model_dump() for t in (payload.trace_overlays or [])]
        clean_title = (payload.title or "").strip()[:200] or "Untitled PCB Analysis"
        clean_rev = (payload.board_revision or "").strip()[:80] or None
        clean_summary = (payload.board_summary or "").strip()[:2000] or None
        clean_notes = payload.notes_md if payload.notes_md is not None else ""

        if analysis_id is not None:
            record = await session.get(PcbAnalysis, analysis_id)
            if record is None:
                raise LookupError(f"PCB analysis {analysis_id} not found")
            if not await cls.can_edit_analysis(session, record, current_user):
                raise PermissionError("Insufficient permissions to edit this PCB analysis.")
            record.title = clean_title
            record.board_revision = clean_rev
            record.board_summary = clean_summary
            record.project_id = payload.project_id
            record.item_id = payload.item_id
            if payload.image_path is not None:
                record.image_path = payload.image_path.strip()[:512] or None
            record.components_json = clean_comps
            record.silkscreen_markers_json = clean_silks
            record.trace_overlays_json = clean_traces
            record.notes_md = clean_notes
            record.updated_at = utcnow()
        else:
            owner_id = current_user.id if current_user.id > 0 else 1
            record = PcbAnalysis(
                title=clean_title,
                board_revision=clean_rev,
                board_summary=clean_summary,
                owner_user_id=owner_id,
                project_id=payload.project_id,
                item_id=payload.item_id,
                image_path=(payload.image_path or "").strip()[:512] or None,
                components_json=clean_comps,
                silkscreen_markers_json=clean_silks,
                trace_overlays_json=clean_traces,
                notes_md=clean_notes,
                analysis_source=(payload.analysis_source or "vision_llm").strip()[:32],
            )
            session.add(record)

        await session.commit()
        await session.refresh(record)
        if record.id is not None:
            await cls.set_active_session(
                session,
                current_user.id,
                record.id,
                viewport_state=payload.viewport_state,
            )
        return record

    @classmethod
    async def delete_analysis(
        cls,
        session: AsyncSession,
        analysis_id: int,
        current_user: CurrentUserContext,
    ) -> None:
        record = await session.get(PcbAnalysis, analysis_id)
        if record is None:
            raise LookupError(f"PCB analysis {analysis_id} not found")
        if not await cls.can_edit_analysis(session, record, current_user):
            raise PermissionError("Insufficient permissions to delete this PCB analysis.")
        active_rec, _ = await cls.get_active_session_state(session, current_user)
        await session.delete(record)
        await session.commit()
        if active_rec is not None and active_rec.id == analysis_id:
            await cls.clear_active_session(session, current_user.id)

    @classmethod
    async def add_component_to_inventory(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        req: PcbAddToInventoryRequest,
    ) -> Item:
        if not current_user.has_permission("item:create"):
            raise PermissionError("Missing required permission: item:create")

        cat = (
            await session.execute(
                select(Category)
                .where(Category.plugin_type == "electronics")
                .order_by(Category.id)
            )
        ).scalars().first()

        attrs: dict[str, Any] = {}
        if req.mpn:
            attrs["mpn"] = req.mpn.strip()
        if req.package:
            attrs["package"] = req.package.strip()
            attrs["footprint"] = req.package.strip()
        if req.value:
            attrs["value"] = req.value.strip()
        if req.ocr_text:
            attrs["ocr_text"] = req.ocr_text.strip()

        crop_path: str | None = None
        if req.image_path and isinstance(req.bbox, dict):
            xmin = float(req.bbox.get("xmin", 0.0))
            ymin = float(req.bbox.get("ymin", 0.0))
            xmax = float(req.bbox.get("xmax", 0.0))
            ymax = float(req.bbox.get("ymax", 0.0))
            if xmax > xmin and ymax > ymin:
                crop_path = ImageService.save_cropped_preview(
                    req.image_path,
                    x=xmin,
                    y=ymin,
                    w=xmax - xmin,
                    h=ymax - ymin,
                )

        qty = max(0.0, float(req.quantity or 0.0))

        item = await InventoryService.create_item(
            session,
            name=req.part_name.strip(),
            user_id=current_user.id if current_user.id > 0 else 1,
            plugin_type="electronics",
            description=(req.role or "").strip() or None,
            category_id=cat.id if cat else None,
            unit="pcs",
            storage_location_id=req.storage_location_id,
            initial_quantity=qty,
            attributes=attrs,
            image_path=req.image_path if req.image_path and req.image_path.startswith("/uploads/") else None,
            crop_image_path=crop_path,
            preview_mode=ItemPreviewMode.CROP if crop_path else ItemPreviewMode.FOOTPRINT,
        )

        if req.analysis_id is not None and req.component_id and item.id is not None:
            analysis = await session.get(PcbAnalysis, req.analysis_id)
            if analysis is not None and await cls.can_edit_analysis(session, analysis, current_user):
                updated_comps = []
                for c in analysis.components_json or []:
                    c_copy = dict(c)
                    if str(c_copy.get("id")) == str(req.component_id):
                        c_copy["matched_item_id"] = item.id
                    updated_comps.append(c_copy)
                analysis.components_json = updated_comps
                analysis.updated_at = utcnow()
                await session.commit()

        return item

    @classmethod
    async def add_component_to_project_bom(
        cls,
        session: AsyncSession,
        *,
        current_user: CurrentUserContext,
        req: PcbAddToBomRequest,
    ) -> dict[str, Any]:
        project = await ProjectService.get_project(session, req.project_id)
        if project is None:
            raise LookupError(f"Project {req.project_id} not found")
        if not await ProjectService.can_edit_project(session, project, current_user):
            raise PermissionError("Missing required permission: project:collaborator")

        target_item_id = req.item_id
        if target_item_id is not None:
            existing = await session.get(Item, target_item_id)
            if existing is None:
                target_item_id = None

        if target_item_id is None:
            if not req.create_if_missing:
                raise ValueError("Item not found in inventory.")
            if not current_user.has_permission("item:create"):
                raise PermissionError("Missing required permission: item:create")
            created = await cls.add_component_to_inventory(
                session,
                current_user=current_user,
                req=PcbAddToInventoryRequest(
                    part_name=req.part_name.strip() or "PCB Component",
                    mpn=req.mpn,
                    package=req.package,
                    value=req.value,
                    quantity=0.0,
                ),
            )
            assert created.id is not None
            target_item_id = created.id

        bom_line = await ProjectService.add_bom_item(
            session,
            req.project_id,
            item_id=target_item_id,
            required_quantity=req.required_quantity,
            notes=req.designator.strip() or None,
        )
        return {
            "project_id": project.id,
            "project_name": project.name,
            "bom_id": bom_line.id,
            "item_id": target_item_id,
            "required_quantity": bom_line.required_quantity,
        }

    @staticmethod
    def export_bom_csv(
        title: str,
        components: list[dict[str, Any]],
        board_revision: str | None = None,
    ) -> tuple[str, str]:
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", (title or "pcb_analysis").strip()).strip("_") or "pcb_analysis"
        filename = f"{safe_slug.lower()}_bom.csv"
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Board",
                "Revision",
                "Designator",
                "Part Name",
                "MPN",
                "Package",
                "Value",
                "Role",
                "Status",
                "Measured Voltage",
                "Measured Resistance",
                "Signal Note",
                "In Stock",
                "Inventory Code",
                "Available Qty",
                "Location",
                "Notes",
            ]
        )
        for comp in components:
            stock = comp.get("stock") if isinstance(comp.get("stock"), dict) else {}
            writer.writerow(
                [
                    title or "PCB Analysis",
                    board_revision or "",
                    comp.get("designator") or "",
                    comp.get("part_name") or "",
                    comp.get("mpn") or "",
                    comp.get("package") or "",
                    comp.get("value") or "",
                    comp.get("role") or "",
                    comp.get("status") or "untested",
                    comp.get("measured_voltage") or "",
                    comp.get("measured_resistance") or "",
                    comp.get("signal_note") or "",
                    "Yes" if comp.get("in_stock") else "No",
                    stock.get("code") or "",
                    stock.get("total_quantity") if stock else 0,
                    stock.get("location_name") or "",
                    comp.get("notes") or "",
                ]
            )
        return filename, buf.getvalue()
