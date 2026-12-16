from __future__ import annotations

from typing import Any


async def get_context(user: Any, context: Any) -> dict[str, Any]:
    summaries = await context.inventory_service.search_items(
        context.session,
        query="type:fasteners",
        locale=context.locale,
    )
    counts = {"FULL": 0, "MEDIUM": 0, "LOW": 0, "EMPTY": 0}
    alerts: list[Any] = []
    for s in summaries:
        lvl = (s.primary_fill_level.value if s.primary_fill_level else "").upper()
        if lvl in counts:
            counts[lvl] += 1
        if lvl in ("LOW", "EMPTY") or s.is_low_stock:
            alerts.append(s)
    return {
        "fasteners_total": len(summaries),
        "fill_counts": counts,
        "fastener_alerts": alerts[:4],
    }
