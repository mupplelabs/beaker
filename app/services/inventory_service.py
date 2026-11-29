from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Category,
    FillLevel,
    Item,
    ItemStock,
    RestockStatus,
    StockTransaction,
    StorageLocation,
    TransactionReason,
    User,
    utcnow,
)
from app.schemas.llm import ElectronicsAttributes
from app.services.qr_service import QrService


@dataclass
class StockRowView:
    stock: ItemStock
    item: Item
    location: StorageLocation
    location_breadcrumb: str
    category_path: str
    total_quantity: float


@dataclass
class ItemSummaryView:
    item: Item
    category_path: str
    total_quantity: float
    stocks: list[tuple[ItemStock, StorageLocation, str]]
    is_low_stock: bool


@dataclass
class CategoryStatView:
    category: Category
    path_str: str
    item_count: int
    child_count: int


class InventoryService:
    """Core repository/service layer for locations, categories, items, and stock."""

    # ------------------------------------------------------------------
    # Storage Locations
    # ------------------------------------------------------------------
    @staticmethod
    async def list_locations(session: AsyncSession) -> list[StorageLocation]:
        stmt = select(StorageLocation).order_by(StorageLocation.parent_id.is_not(None), StorageLocation.name)
        return list((await session.execute(stmt)).scalars().all())

    @staticmethod
    async def get_location(session: AsyncSession, location_id: int) -> StorageLocation | None:
        return await session.get(StorageLocation, location_id)

    @staticmethod
    async def get_location_by_code(session: AsyncSession, code: str) -> StorageLocation | None:
        stmt = select(StorageLocation).where(func.upper(StorageLocation.code) == code.strip().upper())
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def build_location_breadcrumbs(cls, session: AsyncSession) -> dict[int, str]:
        locs = await cls.list_locations(session)
        by_id = {loc.id: loc for loc in locs if loc.id is not None}
        crumbs: dict[int, str] = {}
        for loc_id in by_id:
            parts: list[str] = []
            visited: set[int] = set()
            curr = by_id.get(loc_id)
            while curr is not None and curr.id is not None and curr.id not in visited:
                visited.add(curr.id)
                parts.append(curr.name)
                curr = by_id.get(curr.parent_id) if curr.parent_id else None
            crumbs[loc_id] = " › ".join(reversed(parts))
        return crumbs

    @classmethod
    async def create_location(
        cls,
        session: AsyncSession,
        name: str,
        parent_id: int | None = None,
        description: str | None = None,
        image_path: str | None = None,
    ) -> StorageLocation:
        clean_name = name.strip()
        loc = StorageLocation(
            name=clean_name,
            parent_id=parent_id or None,
            description=description.strip() if description else None,
            image_path=image_path,
        )
        session.add(loc)
        await session.flush()
        assert loc.id is not None
        loc.code = QrService.format_location_code(loc.id)
        await session.commit()
        await session.refresh(loc)
        return loc

    @classmethod
    async def get_or_create_location_path(
        cls,
        session: AsyncSession,
        path_text: str,
    ) -> StorageLocation | None:
        parts = [
            p.strip()
            for p in path_text.replace("›", ">").replace("/", ">").split(">")
            if p.strip()
        ]
        if not parts:
            return None
        parent_id: int | None = None
        current: StorageLocation | None = None
        for part in parts:
            stmt = select(StorageLocation).where(
                func.lower(StorageLocation.name) == part.lower(),
                StorageLocation.parent_id == parent_id
                if parent_id is not None
                else StorageLocation.parent_id.is_(None),
            )
            found = (await session.execute(stmt)).scalar_one_or_none()
            if found is None:
                found = StorageLocation(name=part, parent_id=parent_id)
                session.add(found)
                await session.flush()
                assert found.id is not None
                found.code = QrService.format_location_code(found.id)
            current = found
            parent_id = found.id
        return current

    # ------------------------------------------------------------------
    # Categories
    # ------------------------------------------------------------------
    @staticmethod
    async def list_categories(session: AsyncSession, plugin_type: str | None = None) -> list[Category]:
        stmt = select(Category)
        if plugin_type:
            stmt = stmt.where(or_(Category.plugin_type == plugin_type, Category.plugin_type.is_(None)))
        stmt = stmt.order_by(Category.parent_id.is_not(None), Category.name)
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def build_category_paths(cls, session: AsyncSession) -> dict[int, list[str]]:
        cats = await cls.list_categories(session)
        by_id = {c.id: c for c in cats if c.id is not None}
        paths: dict[int, list[str]] = {}
        for cat_id in by_id:
            parts: list[str] = []
            visited: set[int] = set()
            curr = by_id.get(cat_id)
            while curr is not None and curr.id is not None and curr.id not in visited:
                visited.add(curr.id)
                parts.append(curr.name)
                curr = by_id.get(curr.parent_id) if curr.parent_id else None
            paths[cat_id] = list(reversed(parts))
        return paths

    @classmethod
    async def category_path_exists(cls, session: AsyncSession, path_parts: list[str]) -> int | None:
        clean = [p.strip() for p in path_parts if p and p.strip()]
        if not clean:
            return None
        paths = await cls.build_category_paths(session)
        lower_target = [p.lower() for p in clean]
        for cat_id, existing_parts in paths.items():
            if [p.lower() for p in existing_parts] == lower_target:
                return cat_id
        return None

    @classmethod
    async def ensure_category_path(
        cls,
        session: AsyncSession,
        path_parts: list[str],
        plugin_type: str = "electronics",
    ) -> Category | None:
        clean = [p.strip() for p in path_parts if p and p.strip()]
        if not clean:
            return None
        parent_id: int | None = None
        current: Category | None = None
        for part in clean:
            stmt = select(Category).where(
                func.lower(Category.name) == part.lower(),
                Category.parent_id == parent_id
                if parent_id is not None
                else Category.parent_id.is_(None),
            )
            found = (await session.execute(stmt)).scalar_one_or_none()
            if found is None:
                found = Category(name=part, parent_id=parent_id, plugin_type=plugin_type)
                session.add(found)
                await session.flush()
            current = found
            parent_id = found.id
        return current

    @classmethod
    async def list_categories_with_stats(cls, session: AsyncSession) -> list[CategoryStatView]:
        cats = await cls.list_categories(session)
        paths = await cls.build_category_paths(session)
        item_counts_rows = (
            await session.execute(
                select(Item.category_id, func.count(Item.id))
                .where(Item.category_id.is_not(None))
                .group_by(Item.category_id)
            )
        ).all()
        item_counts = {int(cid): int(cnt) for cid, cnt in item_counts_rows if cid is not None}

        child_counts: dict[int, int] = {}
        for c in cats:
            if c.parent_id is not None:
                child_counts[c.parent_id] = child_counts.get(c.parent_id, 0) + 1

        views = [
            CategoryStatView(
                category=c,
                path_str=" › ".join(paths.get(c.id or 0, [c.name])),
                item_count=item_counts.get(c.id or 0, 0),
                child_count=child_counts.get(c.id or 0, 0),
            )
            for c in cats
            if c.id is not None
        ]
        views.sort(key=lambda v: v.path_str.lower())
        return views

    @classmethod
    async def rename_category(
        cls,
        session: AsyncSession,
        *,
        category_id: int,
        new_name: str,
    ) -> Category:
        clean_name = (new_name or "").strip()
        if not clean_name:
            raise ValueError("Category name must not be empty.")
        cat = await session.get(Category, category_id)
        if cat is None:
            raise ValueError(f"Category {category_id} not found.")

        sibling_stmt = select(Category).where(
            Category.id != category_id,
            func.lower(Category.name) == clean_name.lower(),
            Category.parent_id == cat.parent_id
            if cat.parent_id is not None
            else Category.parent_id.is_(None),
        )
        duplicate = (await session.execute(sibling_stmt)).scalar_one_or_none()
        if duplicate is not None:
            raise ValueError(
                f"Another sibling category named '{clean_name}' already exists; use Merge instead."
            )

        cat.name = clean_name
        await session.commit()
        await session.refresh(cat)
        return cat

    @classmethod
    async def merge_categories(
        cls,
        session: AsyncSession,
        *,
        source_category_id: int,
        target_category_id: int,
    ) -> dict[str, int]:
        if source_category_id == target_category_id:
            raise ValueError("Source and target categories must be different.")

        source = await session.get(Category, source_category_id)
        target = await session.get(Category, target_category_id)
        if source is None or target is None:
            raise ValueError("Source or target category not found.")

        # Prevent cycle: target cannot be a descendant of source
        curr: Category | None = target
        visited: set[int] = set()
        while curr is not None and curr.parent_id is not None and curr.id not in visited:
            if curr.id is not None:
                visited.add(curr.id)
            if curr.parent_id == source_category_id:
                raise ValueError("Cannot merge a parent category into one of its own descendants.")
            curr = await session.get(Category, curr.parent_id)

        return await cls._merge_category_nodes(session, source, target, commit=True)

    @classmethod
    async def _merge_category_nodes(
        cls,
        session: AsyncSession,
        source: Category,
        target: Category,
        *,
        commit: bool = True,
    ) -> dict[str, int]:
        assert source.id is not None and target.id is not None

        items = list(
            (await session.execute(select(Item).where(Item.category_id == source.id))).scalars().all()
        )
        for it in items:
            it.category_id = target.id
            it.updated_at = utcnow()
        moved_items = len(items)

        children = list(
            (await session.execute(select(Category).where(Category.parent_id == source.id)))
            .scalars()
            .all()
        )
        reparented = 0
        for child in children:
            clash_stmt = select(Category).where(
                Category.parent_id == target.id,
                func.lower(Category.name) == child.name.lower(),
                Category.id != child.id,
            )
            clash = (await session.execute(clash_stmt)).scalar_one_or_none()
            if clash is not None:
                sub = await cls._merge_category_nodes(session, child, clash, commit=False)
                moved_items += sub["moved_items"]
                reparented += sub["reparented_children"]
            else:
                child.parent_id = target.id
                reparented += 1

        await session.flush()
        await session.delete(source)
        if commit:
            await session.commit()
        return {
            "moved_items": moved_items,
            "reparented_children": reparented,
            "target_category_id": target.id,
        }

    # ------------------------------------------------------------------
    # Items & Multi-Location Stock
    # ------------------------------------------------------------------
    @classmethod
    async def create_item(
        cls,
        session: AsyncSession,
        *,
        name: str,
        user_id: int,
        plugin_type: str = "electronics",
        description: str | None = None,
        category_id: int | None = None,
        category_path: list[str] | None = None,
        allow_create_category: bool = True,
        unit: str = "pcs",
        min_quantity: float = 0.0,
        storage_location_id: int | None = None,
        initial_quantity: float = 0.0,
        fill_level: FillLevel | None = None,
        attributes: dict[str, Any] | None = None,
        image_path: str | None = None,
    ) -> Item:
        resolved_cat_id = category_id
        if resolved_cat_id is None and category_path:
            existing_id = await cls.category_path_exists(session, category_path)
            if existing_id is not None:
                resolved_cat_id = existing_id
            elif allow_create_category:
                cat = await cls.ensure_category_path(session, category_path, plugin_type=plugin_type)
                resolved_cat_id = cat.id if cat else None

        clean_attrs: dict[str, Any] = {}
        if attributes:
            if plugin_type == "electronics":
                clean_attrs = ElectronicsAttributes.model_validate(attributes).to_clean_dict()
            else:
                clean_attrs = {k: v for k, v in attributes.items() if v not in (None, "")}

        item = Item(
            plugin_type=plugin_type,
            name=name.strip(),
            description=description.strip() if description else None,
            category_id=resolved_cat_id,
            unit=(unit or "pcs").strip(),
            min_quantity=max(0.0, float(min_quantity or 0.0)),
            attributes=clean_attrs,
            image_path=image_path,
            created_by_user_id=user_id if user_id > 0 else None,
        )
        session.add(item)
        await session.flush()
        assert item.id is not None
        item.code = QrService.format_item_code(item.id)

        if storage_location_id is not None:
            qty = max(0.0, float(initial_quantity or 0.0))
            stock = ItemStock(
                item_id=item.id,
                storage_location_id=storage_location_id,
                quantity=qty,
                fill_level=fill_level,
            )
            session.add(stock)
            if qty != 0.0:
                tx = StockTransaction(
                    item_id=item.id,
                    storage_location_id=storage_location_id,
                    user_id=user_id,
                    delta=qty,
                    reason=TransactionReason.INVENTORY,
                    note="Initial stock",
                )
                session.add(tx)

        await session.flush()
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(item)
        return item

    @classmethod
    async def adjust_stock(
        cls,
        session: AsyncSession,
        *,
        item_id: int,
        storage_location_id: int,
        user_id: int,
        delta: float = 0.0,
        set_quantity: float | None = None,
        fill_level: FillLevel | None = None,
        reason: TransactionReason = TransactionReason.USAGE,
        note: str | None = None,
    ) -> ItemStock:
        item = await session.get(Item, item_id)
        if item is None:
            raise ValueError(f"Item {item_id} not found")
        location = await session.get(StorageLocation, storage_location_id)
        if location is None:
            raise ValueError(f"StorageLocation {storage_location_id} not found")

        stmt = select(ItemStock).where(
            ItemStock.item_id == item_id,
            ItemStock.storage_location_id == storage_location_id,
        )
        stock = (await session.execute(stmt)).scalar_one_or_none()
        old_qty = stock.quantity if stock is not None else 0.0
        if stock is None:
            stock = ItemStock(
                item_id=item_id,
                storage_location_id=storage_location_id,
                quantity=0.0,
            )
            session.add(stock)
            await session.flush()

        if set_quantity is not None:
            new_qty = max(0.0, float(set_quantity))
            effective_delta = new_qty - old_qty
        else:
            new_qty = max(0.0, old_qty + float(delta))
            effective_delta = new_qty - old_qty

        stock.quantity = new_qty
        if fill_level is not None:
            stock.fill_level = fill_level
        stock.updated_at = utcnow()
        item.updated_at = utcnow()

        if effective_delta != 0.0 or fill_level is not None:
            tx = StockTransaction(
                item_id=item_id,
                storage_location_id=storage_location_id,
                user_id=user_id,
                delta=effective_delta,
                reason=reason,
                note=note,
            )
            session.add(tx)

        await session.flush()
        await cls.recalculate_restock_flag(session, item)
        await session.commit()
        await session.refresh(stock)
        return stock

    @staticmethod
    async def recalculate_restock_flag(session: AsyncSession, item: Item) -> None:
        assert item.id is not None
        stmt = select(ItemStock).where(ItemStock.item_id == item.id)
        stocks = list((await session.execute(stmt)).scalars().all())
        total_qty = sum(s.quantity for s in stocks)
        has_low_fill = any(s.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for s in stocks)
        below_min = item.min_quantity > 0 and total_qty <= item.min_quantity
        zero_with_stock_row = bool(stocks) and total_qty <= 0 and item.min_quantity >= 0

        if has_low_fill or below_min or (zero_with_stock_row and item.min_quantity > 0):
            if item.restock_status == RestockStatus.OK:
                item.restock_status = RestockStatus.NEEDED
        else:
            if item.restock_status == RestockStatus.NEEDED and not has_low_fill and total_qty > item.min_quantity:
                item.restock_status = RestockStatus.OK

    @classmethod
    async def get_item_summary(cls, session: AsyncSession, item_id: int) -> ItemSummaryView | None:
        item = await session.get(Item, item_id)
        if item is None:
            return None
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session)
        stmt = (
            select(ItemStock, StorageLocation)
            .join(StorageLocation, ItemStock.storage_location_id == StorageLocation.id)
            .where(ItemStock.item_id == item_id)
            .order_by(StorageLocation.name)
        )
        rows = (await session.execute(stmt)).all()
        stocks = [
            (st, loc, loc_crumbs.get(loc.id or 0, loc.name))
            for st, loc in rows
        ]
        total_qty = sum(st.quantity for st, _, _ in stocks)
        has_low_fill = any(st.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for st, _, _ in stocks)
        is_low = (
            item.restock_status in (RestockStatus.NEEDED, RestockStatus.ORDERED)
            or (item.min_quantity > 0 and total_qty <= item.min_quantity)
            or has_low_fill
        )
        cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else "—"
        return ItemSummaryView(
            item=item,
            category_path=cat_str,
            total_quantity=total_qty,
            stocks=stocks,
            is_low_stock=is_low,
        )

    @classmethod
    async def search_items(
        cls,
        session: AsyncSession,
        query: str = "",
        category_id: int | None = None,
        location_id: int | None = None,
    ) -> list[ItemSummaryView]:
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session)

        items_stmt = select(Item).order_by(Item.updated_at.desc(), Item.id.desc())
        if category_id is not None:
            items_stmt = items_stmt.where(Item.category_id == category_id)
        all_items = list((await session.execute(items_stmt)).scalars().all())

        stocks_stmt = select(ItemStock, StorageLocation).join(
            StorageLocation, ItemStock.storage_location_id == StorageLocation.id
        )
        all_stocks = (await session.execute(stocks_stmt)).all()
        stocks_by_item: dict[int, list[tuple[ItemStock, StorageLocation, str]]] = {}
        for st, loc in all_stocks:
            stocks_by_item.setdefault(st.item_id, []).append(
                (st, loc, loc_crumbs.get(loc.id or 0, loc.name))
            )

        q = query.strip().lower()
        results: list[ItemSummaryView] = []
        for item in all_items:
            assert item.id is not None
            item_stocks = stocks_by_item.get(item.id, [])
            if location_id is not None and not any(
                loc.id == location_id for _, loc, _ in item_stocks
            ):
                continue

            cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else ""
            if q:
                attrs_blob = " ".join(str(v) for v in (item.attributes or {}).values())
                locs_blob = " ".join(
                    f"{loc.name} {loc.code or ''} {crumb}" for _, loc, crumb in item_stocks
                )
                haystack = " ".join(
                    [
                        item.name,
                        item.code or "",
                        item.description or "",
                        cat_str,
                        attrs_blob,
                        locs_blob,
                    ]
                ).lower()
                if q not in haystack:
                    continue

            total_qty = sum(st.quantity for st, _, _ in item_stocks)
            has_low_fill = any(
                st.fill_level in (FillLevel.LOW, FillLevel.EMPTY) for st, _, _ in item_stocks
            )
            is_low = (
                item.restock_status in (RestockStatus.NEEDED, RestockStatus.ORDERED)
                or (item.min_quantity > 0 and total_qty <= item.min_quantity)
                or has_low_fill
            )
            results.append(
                ItemSummaryView(
                    item=item,
                    category_path=cat_str or "—",
                    total_quantity=total_qty,
                    stocks=item_stocks,
                    is_low_stock=is_low,
                )
            )
        return results

    @classmethod
    async def get_location_stocks(cls, session: AsyncSession, location_id: int) -> list[StockRowView]:
        loc_crumbs = await cls.build_location_breadcrumbs(session)
        cat_paths = await cls.build_category_paths(session)
        stmt = (
            select(ItemStock, Item, StorageLocation)
            .join(Item, ItemStock.item_id == Item.id)
            .join(StorageLocation, ItemStock.storage_location_id == StorageLocation.id)
            .where(ItemStock.storage_location_id == location_id)
            .order_by(Item.name)
        )
        rows = (await session.execute(stmt)).all()

        totals_stmt = (
            select(ItemStock.item_id, func.sum(ItemStock.quantity))
            .group_by(ItemStock.item_id)
        )
        totals = dict((await session.execute(totals_stmt)).all())

        out: list[StockRowView] = []
        for st, item, loc in rows:
            cat_str = " › ".join(cat_paths.get(item.category_id or 0, [])) if item.category_id else "—"
            out.append(
                StockRowView(
                    stock=st,
                    item=item,
                    location=loc,
                    location_breadcrumb=loc_crumbs.get(loc.id or 0, loc.name),
                    category_path=cat_str,
                    total_quantity=float(totals.get(item.id, st.quantity) or 0.0),
                )
            )
        return out

    @staticmethod
    async def list_recent_transactions(
        session: AsyncSession,
        limit: int = 12,
        item_id: int | None = None,
        location_id: int | None = None,
    ) -> list[tuple[StockTransaction, Item, StorageLocation, User]]:
        stmt = (
            select(StockTransaction, Item, StorageLocation, User)
            .join(Item, StockTransaction.item_id == Item.id)
            .join(StorageLocation, StockTransaction.storage_location_id == StorageLocation.id)
            .join(User, StockTransaction.user_id == User.id)
            .order_by(StockTransaction.timestamp.desc(), StockTransaction.id.desc())
            .limit(limit)
        )
        if item_id is not None:
            stmt = stmt.where(StockTransaction.item_id == item_id)
        if location_id is not None:
            stmt = stmt.where(StockTransaction.storage_location_id == location_id)
        return list((await session.execute(stmt)).all())

    @classmethod
    async def bootstrap_starter_taxonomy(cls, session: AsyncSession) -> None:
        """Seed baseline electronics categories if the category table is empty."""
        existing = (await session.execute(select(func.count(Category.id)))).scalar_one()
        if existing > 0:
            return
        starter_paths = [
            ["Electronics", "Resistors"],
            ["Electronics", "Capacitors"],
            ["Electronics", "Semiconductors", "Transistors"],
            ["Electronics", "Semiconductors", "Diodes & LEDs"],
            ["Electronics", "Integrated Circuits"],
            ["Electronics", "Microcontrollers"],
            ["Electronics", "Connectors"],
        ]
        for path in starter_paths:
            await cls.ensure_category_path(session, path, plugin_type="electronics")
        await session.commit()
