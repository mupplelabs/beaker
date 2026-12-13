from __future__ import annotations

import math
from typing import Any


def _format_time_constant(seconds: float) -> str:
    if seconds <= 0:
        return "0 s"
    if seconds >= 1.0:
        return f"{seconds:.4g} s"
    if seconds >= 1e-3:
        return f"{seconds * 1e3:.4g} ms"
    if seconds >= 1e-6:
        return f"{seconds * 1e6:.4g} µs"
    return f"{seconds * 1e9:.4g} ns"


async def execute(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    es = ctx.eseries_service
    calc_mode = str(payload.get("calc_mode") or "find_rc").strip().lower()
    filter_type = (
        "highpass"
        if str(payload.get("filter_type") or "lowpass").strip().lower() == "highpass"
        else "lowpass"
    )
    series = es.normalize_series(str(payload.get("series") or "E24"))
    in_stock_only = bool(payload.get("in_stock_only", False))

    stocked_resistors = await es.list_in_stock_passives(ctx.session, "resistor")
    stocked_capacitors = await es.list_in_stock_passives(ctx.session, "capacitor")

    if calc_mode == "analyze_rc":
        r_val = es.parse_engineering_value(payload.get("resistance", "10k"), kind="resistance")
        c_val = es.parse_engineering_value(payload.get("capacitance", "100n"), kind="capacitance")
        if r_val is None or r_val <= 0:
            raise ValueError("Enter a positive resistance R (e.g. 1k, 10k, 4.7 kΩ).")
        if c_val is None or c_val <= 0:
            raise ValueError("Enter a positive capacitance C (e.g. 100n, 10nF, 1µF, 22pF).")

        tau = r_val * c_val
        fc = 1.0 / (2.0 * math.pi * tau)
        r_hits = es.find_matching_stock(stocked_resistors, r_val)
        c_hits = es.find_matching_stock(stocked_capacitors, c_val)

        return {
            "calc_mode": "analyze_rc",
            "filter_type": filter_type,
            "r_ohms": r_val,
            "r_label": es.format_ohms(r_val),
            "c_farads": c_val,
            "c_label": es.format_farads(c_val),
            "cutoff_hz": round(fc, 4),
            "cutoff_label": es.format_frequency(fc),
            "tau_seconds": tau,
            "tau_label": _format_time_constant(tau),
            "r_stock": r_hits[0].to_dict() if r_hits else None,
            "c_stock": c_hits[0].to_dict() if c_hits else None,
            "stocked_passives_scanned": len(stocked_resistors) + len(stocked_capacitors),
        }

    # Default mode: find_rc for target cutoff frequency fc
    fc_target = es.parse_engineering_value(payload.get("cutoff_hz", "1k"), kind="frequency")
    r_min = es.parse_engineering_value(payload.get("r_min", "470"), kind="resistance")
    r_max = es.parse_engineering_value(payload.get("r_max", "470k"), kind="resistance")

    if fc_target is None or fc_target <= 0:
        raise ValueError("Enter a positive cutoff frequency fc (e.g. 50Hz, 1k, 15.9 kHz).")
    if r_min is None or r_min <= 0 or r_max is None or r_max < r_min:
        raise ValueError("Enter a valid resistor search range (e.g. 470 to 470k).")

    # Standard E-series resistors + stocked resistors in range
    std_r = es.generate_eseries_values(series, min_val=r_min, max_val=r_max)
    stock_r = [item.value_num for item in stocked_resistors if r_min <= item.value_num <= r_max]
    r_pool = sorted(set(std_r + stock_r))
    if len(r_pool) > 150:
        step = max(1, len(r_pool) // 120)
        r_pool = sorted(set(r_pool[::step] + stock_r))

    # Capacitors typically follow E12 (or E6/E24) from 10 pF to 1000 µF + stocked capacitors
    cap_series = "E12" if series == "E12" else "E24"
    std_c = es.generate_eseries_values(cap_series, min_val=10e-12, max_val=1000e-6)
    stock_c = [item.value_num for item in stocked_capacitors if 1e-12 <= item.value_num <= 1e-1]
    c_pool = sorted(set(std_c + stock_c))

    target_tau = 1.0 / (2.0 * math.pi * fc_target)
    scored: list[dict[str, Any]] = []

    for r_val in r_pool:
        ideal_c = target_tau / r_val
        if ideal_c < 5e-12 or ideal_c > 2000e-6:
            continue

        nearby_c = sorted(c_pool, key=lambda c: abs(math.log(max(c, 1e-15) / ideal_c)))[:3]
        nearby_stock_c = [
            sc for sc in stock_c if abs(sc - ideal_c) / max(ideal_c, 1e-15) <= 0.25
        ][:2]
        c_candidates = sorted(set(nearby_c + nearby_stock_c))

        r_hits = es.find_matching_stock(stocked_resistors, r_val)
        best_r_stock = r_hits[0].to_dict() if r_hits else None

        for c_val in c_candidates:
            c_hits = es.find_matching_stock(stocked_capacitors, c_val, rel_tolerance=0.05)
            best_c_stock = c_hits[0].to_dict() if c_hits else None
            stock_count = int(best_r_stock is not None) + int(best_c_stock is not None)
            if in_stock_only and stock_count < 2:
                continue

            tau = r_val * c_val
            actual_fc = 1.0 / (2.0 * math.pi * tau)
            err_pct = ((actual_fc - fc_target) / fc_target) * 100.0
            abs_err = abs(err_pct)
            if abs_err > 15.0:
                continue

            rank_score = abs_err - (0.5 * stock_count if abs_err <= 3.5 else 0.1 * stock_count)
            scored.append(
                {
                    "r_ohms": r_val,
                    "r_label": es.format_ohms(r_val),
                    "c_farads": c_val,
                    "c_label": es.format_farads(c_val),
                    "actual_fc_hz": round(actual_fc, 3),
                    "actual_fc_label": es.format_frequency(actual_fc),
                    "tau_label": _format_time_constant(tau),
                    "error_pct": round(err_pct, 2),
                    "abs_error_pct": round(abs_err, 3),
                    "stock_count": stock_count,
                    "r_stock": best_r_stock,
                    "c_stock": best_c_stock,
                    "_rank": rank_score,
                }
            )

    scored.sort(key=lambda p: (p["_rank"], p["abs_error_pct"], -p["stock_count"]))
    unique_pairs: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for pair in scored:
        key = (pair["r_label"], pair["c_label"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        clean = {k: v for k, v in pair.items() if k != "_rank"}
        unique_pairs.append(clean)
        if len(unique_pairs) >= 8:
            break

    return {
        "calc_mode": "find_rc",
        "filter_type": filter_type,
        "target_fc_hz": fc_target,
        "target_fc_label": es.format_frequency(fc_target),
        "target_tau_label": _format_time_constant(target_tau),
        "series": series,
        "stocked_passives_scanned": len(stocked_resistors) + len(stocked_capacitors),
        "pairs": unique_pairs,
    }
