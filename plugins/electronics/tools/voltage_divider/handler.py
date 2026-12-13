from __future__ import annotations

from typing import Any


async def execute(payload: dict[str, Any], ctx: Any) -> dict[str, Any]:
    es = ctx.eseries_service

    v_in = es.parse_engineering_value(payload.get("v_in", "5"), kind="voltage")
    v_out = es.parse_engineering_value(payload.get("v_out", "3.3"), kind="voltage")
    r_min = es.parse_engineering_value(payload.get("r_min", "1k"), kind="resistance")
    r_max = es.parse_engineering_value(payload.get("r_max", "100k"), kind="resistance")
    series = es.normalize_series(str(payload.get("series") or "E24"))
    in_stock_only = bool(payload.get("in_stock_only", False))

    if v_in is None or v_in <= 0:
        raise ValueError("Enter a positive input voltage Vin (e.g. 5V, 12V, 24V).")
    if v_out is None or v_out <= 0 or v_out >= v_in:
        raise ValueError("Target output voltage Vout must be greater than 0V and less than Vin.")
    if r_min is None or r_min <= 0 or r_max is None or r_max < r_min:
        raise ValueError("Enter a valid resistor range (e.g. Min 1k, Max 100k).")

    stocked_resistors = await es.list_in_stock_passives(ctx.session, "resistor")

    # Build candidate pool: standard E-series values + unique stocked values within range
    std_values = es.generate_eseries_values(series, min_val=r_min, max_val=r_max)
    stock_values = [
        item.value_num
        for item in stocked_resistors
        if r_min <= item.value_num <= r_max
    ]
    candidate_pool = sorted(set(std_values + stock_values))
    if len(candidate_pool) > 160:
        # Subsample evenly if someone asks for E96 across 6 decades
        step = max(1, len(candidate_pool) // 140)
        candidate_pool = sorted(set(candidate_pool[::step] + stock_values))

    ideal_ratio = v_out / (v_in - v_out)  # R2 / R1 = Vout / (Vin - Vout)
    scored_pairs: list[dict[str, Any]] = []

    for r1 in candidate_pool:
        ideal_r2 = r1 * ideal_ratio
        if ideal_r2 < r_min * 0.5 or ideal_r2 > r_max * 2.0:
            continue

        # Pick up to 3 closest R2 values from candidate_pool
        nearby_r2 = sorted(candidate_pool, key=lambda c: abs(c - ideal_r2))[:3]
        # Also include closest in-stock R2 if within 15%
        nearby_stock_r2 = [
            sv for sv in stock_values if abs(sv - ideal_r2) / max(ideal_r2, 1e-9) <= 0.15
        ][:2]
        r2_candidates = sorted(set(nearby_r2 + nearby_stock_r2))

        r1_hits = es.find_matching_stock(stocked_resistors, r1)
        best_r1_stock = r1_hits[0].to_dict() if r1_hits else None

        for r2 in r2_candidates:
            if not (r_min <= r2 <= r_max):
                continue
            r2_hits = es.find_matching_stock(stocked_resistors, r2)
            best_r2_stock = r2_hits[0].to_dict() if r2_hits else None
            stock_count = int(best_r1_stock is not None) + int(best_r2_stock is not None)
            if in_stock_only and stock_count < 2:
                continue

            actual_vout = v_in * (r2 / (r1 + r2))
            err_pct = ((actual_vout - v_out) / v_out) * 100.0
            abs_err = abs(err_pct)
            if abs_err > 12.0:
                continue

            total_r = r1 + r2
            i_div_ma = (v_in / total_r) * 1000.0
            power_mw = ((v_in * v_in) / total_r) * 1000.0

            # Ranking penalty: strongly favor low error, with a practical bonus for in-stock availability
            # when error is already small (e.g. < 2%)
            rank_score = abs_err - (0.35 * stock_count if abs_err <= 2.5 else 0.05 * stock_count)

            scored_pairs.append(
                {
                    "r1_ohms": r1,
                    "r1_label": es.format_ohms(r1),
                    "r2_ohms": r2,
                    "r2_label": es.format_ohms(r2),
                    "actual_vout": round(actual_vout, 4),
                    "error_pct": round(err_pct, 2),
                    "abs_error_pct": round(abs_err, 3),
                    "current_ma": round(i_div_ma, 3),
                    "power_mw": round(power_mw, 2),
                    "stock_count": stock_count,
                    "r1_stock": best_r1_stock,
                    "r2_stock": best_r2_stock,
                    "_rank": rank_score,
                }
            )

    # Deduplicate identical (r1_label, r2_label) pairs
    scored_pairs.sort(key=lambda p: (p["_rank"], p["abs_error_pct"], -p["stock_count"]))
    unique_pairs: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for pair in scored_pairs:
        key = (pair["r1_label"], pair["r2_label"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        clean = {k: v for k, v in pair.items() if k != "_rank"}
        unique_pairs.append(clean)
        if len(unique_pairs) >= 8:
            break

    return {
        "v_in": v_in,
        "v_out_target": v_out,
        "series": series,
        "ideal_ratio_r2_over_r1": round(ideal_ratio, 4),
        "stocked_resistors_scanned": len(stocked_resistors),
        "pairs": unique_pairs,
    }
