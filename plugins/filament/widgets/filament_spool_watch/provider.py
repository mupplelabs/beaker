from __future__ import annotations

from typing import Any

LOW_SPOOL_G = 200.0


async def get_context(user: Any, context: Any) -> dict[str, Any]:
    summaries = await context.inventory_service.search_items(
        context.session,
        query="type:filament",
        locale=context.locale,
    )
    total_g = 0.0
    low: list[Any] = []
    for s in summaries:
        grams = float(s.total_quantity or 0.0)
        total_g += grams
        if grams <= LOW_SPOOL_G or s.is_low_stock:
            low.append(s)
    ams_snapshot = None
    ams_pending_count = 0
    try:
        from app.services.integrations.ams_sync_service import AmsSyncService
        from app.services.integrations.bambu_service import BambuService

        ams_snapshot = await BambuService.get_last_ams_snapshot(context.session)
        ams_pending_count = await AmsSyncService.count_pending_events(context.session)
    except Exception:
        ams_snapshot = None
        ams_pending_count = 0

    return {
        "spool_total": len(summaries),
        "spool_total_kg": round(total_g / 1000.0, 2),
        "spool_low_count": len(low),
        "spool_alerts": low[:4],
        "low_spool_g": int(LOW_SPOOL_G),
        "ams_snapshot": ams_snapshot,
        "ams_pending_count": ams_pending_count,
    }
