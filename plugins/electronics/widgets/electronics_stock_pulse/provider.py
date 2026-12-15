from __future__ import annotations

from typing import Any


async def get_context(user: Any, context: Any) -> dict[str, Any]:
    summaries = await context.inventory_service.search_items(
        context.session,
        query="type:electronics",
        locale=context.locale,
    )
    packages: set[str] = set()
    low_stock: list[Any] = []
    for s in summaries:
        pkg = str((s.item.attributes or {}).get("package") or "").strip()
        if pkg:
            packages.add(pkg.upper())
        if s.is_low_stock:
            low_stock.append(s)
    return {
        "electronics_total": len(summaries),
        "distinct_packages": len(packages),
        "electronics_low_count": len(low_stock),
        "electronics_low_samples": low_stock[:4],
    }
