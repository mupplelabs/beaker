from __future__ import annotations

import base64
import json
import re
from typing import Any

from sqlalchemy import select

from app.models import Item, ItemStock, StorageLocation
from app.services.llm_service import LLMService
from app.services.settings_service import SettingsService

# Offline reference profiles for common workshop development boards
_KNOWN_BOARD_PROFILES: tuple[tuple[tuple[str, ...], str, list[dict[str, str]]], ...] = (
    (
        ("esp32-devkit", "esp32 devkit", "esp32-wroom", "esp32 wroom"),
        "ESP32-DevKitC (ESP32-WROOM-32)",
        [
            {"designator": "U1", "part_name": "ESP32-WROOM-32D", "role": "Wi-Fi / BLE SoC Module", "package": "Module-38Pin", "query": "ESP32-WROOM"},
            {"designator": "U2", "part_name": "CP2102N", "role": "USB-to-UART Bridge", "package": "QFN-28", "query": "CP2102"},
            {"designator": "U3", "part_name": "AMS1117-3.3", "role": "3.3V 1A LDO Regulator", "package": "SOT-223", "query": "AMS1117-3.3"},
            {"designator": "Q1/Q2", "part_name": "S8050", "role": "Auto-Reset NPN Transistor Pair", "package": "SOT-23", "query": "S8050"},
            {"designator": "D1", "part_name": "SS14 / MBR0520", "role": "USB 5V Reverse-Protection Schottky", "package": "SMA / SOD-123", "query": "SS14"},
            {"designator": "C1/C2", "part_name": "100 nF MLCC", "role": "3.3V Rail Decoupling Capacitor", "package": "0603", "query": "100nF", "passive_kind": "capacitor"},
            {"designator": "C3", "part_name": "10 µF MLCC", "role": "LDO Output Bulk Capacitor", "package": "0805", "query": "10uF", "passive_kind": "capacitor"},
            {"designator": "R1/R2", "part_name": "10 kΩ Resistor", "role": "EN / Boot Pull-Up Resistor", "package": "0603", "query": "10k", "passive_kind": "resistor"},
        ],
    ),
    (
        ("arduino nano", "nano v3", "atmega328p nano"),
        "Arduino Nano V3 (ATmega328P / CH340)",
        [
            {"designator": "U1", "part_name": "ATmega328P-AU", "role": "8-bit AVR Microcontroller", "package": "TQFP-32", "query": "ATmega328P"},
            {"designator": "U2", "part_name": "CH340G", "role": "USB-to-Serial Bridge", "package": "SOIC-16", "query": "CH340G"},
            {"designator": "U3", "part_name": "AMS1117-5.0", "role": "5.0V LDO Voltage Regulator", "package": "SOT-223", "query": "AMS1117-5.0"},
            {"designator": "Y1", "part_name": "16 MHz Resonator / Crystal", "role": "MCU System Clock", "package": "SMD-3213 / HC-49S", "query": "16MHz"},
            {"designator": "D1", "part_name": "SS14", "role": "VUSB Auto-Selector Schottky Diode", "package": "SMA", "query": "SS14"},
            {"designator": "R1–R4", "part_name": "1 kΩ Resistor", "role": "UART Series & LED Current Limiter", "package": "0603 / 0805", "query": "1k", "passive_kind": "resistor"},
            {"designator": "C1–C4", "part_name": "100 nF MLCC", "role": "VCC & DTR Auto-Reset Capacitor", "package": "0603 / 0805", "query": "100nF", "passive_kind": "capacitor"},
        ],
    ),
    (
        ("bluepill", "blue pill", "stm32f103c8"),
        "STM32F103C8T6 BluePill",
        [
            {"designator": "U1", "part_name": "STM32F103C8T6", "role": "ARM Cortex-M3 72MHz MCU", "package": "LQFP-48", "query": "STM32F103"},
            {"designator": "U2", "part_name": "RT9193-33 / ME6211C33", "role": "3.3V 300mA Low-Noise LDO", "package": "SOT-23-5", "query": "ME6211"},
            {"designator": "Y1", "part_name": "8 MHz Crystal", "role": "HSE High-Speed Clock", "package": "HC-49S", "query": "8MHz"},
            {"designator": "Y2", "part_name": "32.768 kHz Crystal", "role": "LSE RTC Clock", "package": "Cylinder 3x8mm", "query": "32.768kHz"},
            {"designator": "R10", "part_name": "1.5 kΩ Resistor", "role": "USB D+ Pull-Up Resistor", "package": "0603", "query": "1.5k", "passive_kind": "resistor"},
            {"designator": "C1–C5", "part_name": "100 nF MLCC", "role": "VDD Decoupling Capacitor", "package": "0603", "query": "100nF", "passive_kind": "capacitor"},
        ],
    ),
    (
        ("raspberry pi pico", "rp2040", "pi pico"),
        "Raspberry Pi Pico (RP2040)",
        [
            {"designator": "U1", "part_name": "RP2040", "role": "Dual Cortex-M0+ Microcontroller", "package": "QFN-56", "query": "RP2040"},
            {"designator": "U3", "part_name": "W25Q16JVUXIQ", "role": "2MB QSPI NOR Flash", "package": "USON-8 / SOIC-8", "query": "W25Q16"},
            {"designator": "U2", "part_name": "RT6150B-33GQW", "role": "3.3V Buck-Boost SMPS", "package": "WDFN-10", "query": "RT6150"},
            {"designator": "Y1", "part_name": "12 MHz Crystal", "role": "Reference Oscillator", "package": "SMD-3225", "query": "12MHz"},
            {"designator": "C1–C8", "part_name": "100 nF MLCC", "role": "Core & IO Decoupling", "package": "0402", "query": "100nF", "passive_kind": "capacitor"},
        ],
    ),
)

_TOKEN_MPN_RE = re.compile(
    r"\b([A-Z]{2,6}\d{2,5}[A-Z0-9.\-]{0,10})\b"
)


def _extract_heuristic_subcomponents(board_query: str) -> tuple[str, list[dict[str, str]]]:
    q_clean = (board_query or "").strip()
    q_low = q_clean.lower()

    for keywords, board_title, profile_parts in _KNOWN_BOARD_PROFILES:
        if any(kw in q_low for kw in keywords):
            return board_title, [dict(p) for p in profile_parts]

    extracted: list[dict[str, str]] = []
    seen: set[str] = set()

    # 1. Extract uppercase IC / Semiconductor MPN tokens (e.g. AMS1117-3.3, CH340G, NE555P, LM2596)
    for idx, match in enumerate(_TOKEN_MPN_RE.finditer(q_clean), start=1):
        mpn = match.group(1).strip("-.")
        if mpn.upper() in ("PCB", "SMD", "THT", "USB", "LED", "DIP", "QFN", "SOT", "SOIC"):
            continue
        if mpn.lower() in seen:
            continue
        seen.add(mpn.lower())
        role = "Voltage Regulator" if any(p in mpn.upper() for p in ("1117", "7805", "2596", "1584", "6211")) else (
            "USB / Interface IC" if any(p in mpn.upper() for p in ("CH340", "CP210", "FT232", "MAX232")) else "Integrated Circuit / Semiconductor"
        )
        extracted.append(
            {
                "designator": f"U{idx}",
                "part_name": mpn,
                "role": role,
                "package": "SMD / THT",
                "query": mpn,
            }
        )

    # 2. Extract resistor/capacitor value tokens mentioned in query (e.g. 10k, 4.7k, 100nF, 10uF)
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
                "query": tok,
                "passive_kind": "capacitor",
            }
        )

    title = q_clean if q_clean else "Custom PCB Assembly"
    return title, extracted


async def _try_llm_pcb_decompose(
    session: Any,
    board_query: str,
    image_bytes: bytes | None,
) -> tuple[str, list[dict[str, str]]] | None:
    """Optional Vision/Text LLM sub-component decomposition when a live LLM endpoint is reachable."""
    if not image_bytes:
        return None
    try:
        llm_cfg = await SettingsService.get_effective_llm_config(session)
        # Keep PCB Inspector snappy: skip network call if using unconfigured default localhost placeholder without key
        if (
            llm_cfg.provider == "openai_compatible"
            and "localhost:1234" in (llm_cfg.base_url or "")
            and (llm_cfg.api_key in ("", "not-needed"))
        ):
            return None

        sub_prompt = (
            "SUB-COMPONENT PCB INSPECTOR MODE: Decompose this PCB photo into its distinct onboard "
            "ICs, voltage regulators, crystals, connectors, and key passives (up to 10 components). "
            f"User context: {board_query or 'PCB macro inspection'}"
        )
        outcome = await LLMService.extract_multimodal_components(
            session,
            prompt_text=sub_prompt,
            image_bytes=image_bytes,
            image_mime="image/jpeg",
            existing_categories=[["Electronics", "Integrated Circuits"], ["Electronics", "Passives"]],
            locale="en",
        )
        if outcome.used_fallback or not outcome.items:
            return None
        parts: list[dict[str, str]] = []
        for idx, res in enumerate(outcome.items[:12], start=1):
            attrs = res.attributes or {}
            mpn_or_val = str(attrs.get("mpn") or attrs.get("value") or res.suggested_name)
            cls_low = str(attrs.get("component_class") or "").lower()
            p_kind = "resistor" if "resistor" in cls_low else ("capacitor" if "capacitor" in cls_low else "")
            entry: dict[str, str] = {
                "designator": f"#{idx}",
                "part_name": res.suggested_name,
                "role": res.description or "Onboard Component",
                "package": str(attrs.get("package") or attrs.get("footprint") or ""),
                "query": mpn_or_val,
            }
            if p_kind:
                entry["passive_kind"] = p_kind
            parts.append(entry)
        return (board_query or "AI-Inspected PCB"), parts
    except Exception:
        return None


async def execute(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    es = ctx.eseries_service
    board_query = str(payload.get("board_query") or "").strip()
    image_data_url = str(payload.get("image_data_url") or "").strip()

    image_bytes: bytes | None = None
    if image_data_url.startswith("data:image/") and "," in image_data_url:
        try:
            b64_part = image_data_url.split(",", 1)[1]
            image_bytes = base64.b64decode(b64_part)
        except Exception:
            image_bytes = None

    if not board_query and not image_bytes:
        raise ValueError(
            "Enter a board model / IC markings (e.g. 'ESP32-DevKitC' or 'AMS1117-3.3 CH340G 100nF') or attach a PCB photo."
        )

    analysis_source = "offline_profile"
    llm_parsed = await _try_llm_pcb_decompose(ctx.session, board_query, image_bytes)
    if llm_parsed is not None:
        board_title, raw_components = llm_parsed
        analysis_source = "vision_llm"
    else:
        board_title, raw_components = _extract_heuristic_subcomponents(board_query)

    # Load inventory items + stock locations for cross-checking replacement/BOM stock
    stocked_resistors = await es.list_in_stock_passives(ctx.session, "resistor")
    stocked_capacitors = await es.list_in_stock_passives(ctx.session, "capacitor")

    all_items = list(
        (await ctx.session.execute(select(Item).where(Item.plugin_type == "electronics")))
        .scalars()
        .all()
    )
    stock_rows = (
        await ctx.session.execute(
            select(ItemStock, StorageLocation)
            .join(StorageLocation, StorageLocation.id == ItemStock.storage_location_id)
            .where(ItemStock.quantity > 0)
        )
    ).all()
    stocks_by_item: dict[int, list[tuple[ItemStock, StorageLocation]]] = {}
    for st, loc in stock_rows:
        stocks_by_item.setdefault(st.item_id, []).append((st, loc))

    enriched: list[dict[str, Any]] = []
    in_stock_total = 0

    for comp in raw_components:
        p_kind = comp.get("passive_kind", "")
        q_tok = comp.get("query", "").strip()
        matched_stock: dict[str, Any] | None = None

        if p_kind in ("resistor", "capacitor"):
            parse_k = "resistance" if p_kind == "resistor" else "capacitance"
            target_val = es.parse_engineering_value(q_tok, kind=parse_k)
            pool = stocked_resistors if p_kind == "resistor" else stocked_capacitors
            if target_val:
                hits = es.find_matching_stock(pool, target_val, rel_tolerance=0.05)
                if hits:
                    matched_stock = hits[0].to_dict()
        if matched_stock is None and q_tok:
            q_low = q_tok.lower()
            for item in all_items:
                if item.id is None:
                    continue
                item_stocks = stocks_by_item.get(item.id, [])
                qty = sum(float(s.quantity or 0.0) for s, _ in item_stocks) + max(
                    0.0, float(item.unassigned_quantity or 0.0)
                )
                if qty <= 0:
                    continue
                attrs = item.attributes or {}
                mpn_low = str(attrs.get("mpn") or "").lower()
                name_low = (item.name or "").lower()
                if q_low in mpn_low or q_low in name_low or (mpn_low and mpn_low in q_low):
                    loc_name = item_stocks[0][1].name if item_stocks else "Unassigned"
                    matched_stock = {
                        "item_id": item.id,
                        "code": item.code or f"ITM-{item.id}",
                        "name": item.name,
                        "total_quantity": qty,
                        "unit": item.unit or "pcs",
                        "location_name": loc_name,
                    }
                    break

        if matched_stock is not None:
            in_stock_total += 1

        enriched.append(
            {
                "designator": comp.get("designator", "—"),
                "part_name": comp.get("part_name", q_tok),
                "role": comp.get("role", ""),
                "package": comp.get("package", ""),
                "in_stock": matched_stock is not None,
                "stock": matched_stock,
            }
        )

    return {
        "board_title": board_title,
        "analysis_source": analysis_source,
        "subcomponents_count": len(enriched),
        "in_stock_count": in_stock_total,
        "missing_count": max(0, len(enriched) - in_stock_total),
        "subcomponents": enriched,
    }
