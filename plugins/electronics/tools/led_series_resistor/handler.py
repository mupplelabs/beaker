from __future__ import annotations

from typing import Any


def _recommend_wattage_label(power_watts: float) -> str:
    safe_watts = max(power_watts * 2.0, 0.01)
    for rating, label in (
        (0.125, "1/8 W (0.125 W)"),
        (0.25, "1/4 W (0.25 W)"),
        (0.5, "1/2 W (0.5 W)"),
        (1.0, "1 W"),
        (2.0, "2 W"),
        (5.0, "5 W"),
    ):
        if safe_watts <= rating:
            return label
    return f"{round(safe_watts, 1)} W+"


async def execute(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    es = ctx.eseries_service

    v_supply = es.parse_engineering_value(payload.get("v_supply", "5"), kind="voltage")
    v_forward = es.parse_engineering_value(payload.get("v_forward", "2.0"), kind="voltage")
    raw_if = str(payload.get("i_forward_ma", "15")).strip()
    # Support "15" (mA), "15mA", or "0.015A"
    if raw_if.lower().endswith("a") and not raw_if.lower().endswith("ma") and not raw_if.lower().endswith("ua"):
        parsed_a = es.parse_engineering_value(raw_if, kind="current")
        i_ma = (parsed_a * 1000.0) if parsed_a is not None else None
    else:
        parsed_raw = es.parse_engineering_value(raw_if.replace("mA", "").replace("ma", ""), kind="generic")
        i_ma = parsed_raw

    try:
        led_count = int(payload.get("led_count", 1) or 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("LED count must be a positive integer.") from exc

    series = es.normalize_series(str(payload.get("series") or "E24"))

    if v_supply is None or v_supply <= 0:
        raise ValueError("Enter a positive supply voltage Vs (e.g. 3.3V, 5V, 12V).")
    if v_forward is None or v_forward <= 0:
        raise ValueError("Enter a positive LED forward voltage Vf (e.g. 2.0V, 3.2V).")
    if led_count < 1 or led_count > 100:
        raise ValueError("Series LED count must be between 1 and 100.")
    if i_ma is None or i_ma <= 0 or i_ma > 5000:
        raise ValueError("Target LED current If must be between 0.1 mA and 5000 mA.")

    total_vf = v_forward * led_count
    v_drop = v_supply - total_vf
    if v_drop <= 0:
        raise ValueError(
            f"Supply voltage ({v_supply:g} V) must exceed total LED drop ({led_count} × {v_forward:g} V = {total_vf:g} V)."
        )

    i_amps = i_ma / 1000.0
    r_exact = v_drop / i_amps
    p_exact_w = v_drop * i_amps

    r_safe_std = es.nearest_eseries(r_exact, series, direction="up")
    i_safe_ma = (v_drop / r_safe_std) * 1000.0 if r_safe_std > 0 else i_ma
    p_safe_mw = ((v_drop * v_drop) / r_safe_std) * 1000.0 if r_safe_std > 0 else p_exact_w * 1000.0

    stocked_resistors = await es.list_in_stock_passives(ctx.session, "resistor")
    exact_stock_hits = es.find_matching_stock(stocked_resistors, r_safe_std)

    # Collect practical in-stock resistors between 0.75 * r_exact (max +33% current) and 3.5 * r_exact
    stocked_options: list[dict[str, Any]] = []
    seen_item_ids: set[int] = set()
    candidates = [
        item
        for item in stocked_resistors
        if (r_exact * 0.75) <= item.value_num <= (r_exact * 3.5)
    ]
    # Prefer values >= 0.95 * r_exact (safe current) closest to r_safe_std
    candidates.sort(
        key=lambda item: (
            0 if item.value_num >= r_exact * 0.95 else 1,
            abs(item.value_num - r_safe_std) / max(r_safe_std, 1e-9),
            -item.total_quantity,
        )
    )
    for item in candidates:
        if item.item_id in seen_item_ids:
            continue
        seen_item_ids.add(item.item_id)
        actual_if_ma = (v_drop / item.value_num) * 1000.0
        actual_p_mw = ((v_drop * v_drop) / item.value_num) * 1000.0
        is_safe_current = actual_if_ma <= (i_ma * 1.05)
        stocked_options.append(
            {
                "item": item.to_dict(),
                "actual_current_ma": round(actual_if_ma, 2),
                "power_mw": round(actual_p_mw, 1),
                "is_safe_current": is_safe_current,
                "rec_wattage": _recommend_wattage_label(actual_p_mw / 1000.0),
            }
        )
        if len(stocked_options) >= 6:
            break

    return {
        "v_supply": v_supply,
        "v_forward": v_forward,
        "led_count": led_count,
        "v_drop": round(v_drop, 3),
        "target_current_ma": round(i_ma, 2),
        "series": series,
        "r_exact_ohms": round(r_exact, 2),
        "r_exact_label": es.format_ohms(r_exact),
        "r_safe_ohms": r_safe_std,
        "r_safe_label": es.format_ohms(r_safe_std),
        "safe_current_ma": round(i_safe_ma, 2),
        "safe_power_mw": round(p_safe_mw, 1),
        "recommended_wattage": _recommend_wattage_label(max(p_exact_w, p_safe_mw / 1000.0)),
        "safe_standard_stock": exact_stock_hits[0].to_dict() if exact_stock_hits else None,
        "stocked_alternatives": stocked_options,
        "stocked_resistors_scanned": len(stocked_resistors),
    }
