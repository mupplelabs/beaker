from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import re
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Category, Item, ItemStock, StorageLocation

# Standard IEC 60063 E-series mantissas
E_SERIES_MANTISSAS: dict[str, tuple[float, ...]] = {
    "E6": (1.0, 1.5, 2.2, 3.3, 4.7, 6.8),
    "E12": (1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2),
    "E24": (
        1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0,
        3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1,
    ),
    "E48": (
        1.00, 1.05, 1.10, 1.15, 1.21, 1.27, 1.33, 1.40, 1.47, 1.54, 1.62, 1.69,
        1.78, 1.87, 1.96, 2.05, 2.15, 2.26, 2.37, 2.49, 2.61, 2.74, 2.87, 3.01,
        3.16, 3.32, 3.48, 3.65, 3.83, 4.02, 4.22, 4.42, 4.64, 4.87, 5.11, 5.36,
        5.62, 5.90, 6.19, 6.49, 6.81, 7.15, 7.50, 7.87, 8.25, 8.66, 9.09, 9.53,
    ),
    "E96": (
        1.00, 1.02, 1.05, 1.07, 1.10, 1.13, 1.15, 1.18, 1.21, 1.24, 1.27, 1.30,
        1.33, 1.37, 1.40, 1.43, 1.47, 1.50, 1.54, 1.58, 1.62, 1.65, 1.69, 1.74,
        1.78, 1.82, 1.87, 1.91, 1.96, 2.00, 2.05, 2.10, 2.15, 2.21, 2.26, 2.32,
        2.37, 2.43, 2.49, 2.55, 2.61, 2.67, 2.74, 2.80, 2.87, 2.94, 3.01, 3.09,
        3.16, 3.24, 3.32, 3.40, 3.48, 3.57, 3.65, 3.74, 3.83, 3.92, 4.02, 4.12,
        4.22, 4.32, 4.42, 4.53, 4.64, 4.75, 4.87, 4.99, 5.11, 5.23, 5.36, 5.49,
        5.62, 5.76, 5.90, 6.04, 6.19, 6.34, 6.49, 6.65, 6.81, 6.98, 7.15, 7.32,
        7.50, 7.68, 7.87, 8.06, 8.25, 8.45, 8.66, 8.87, 9.09, 9.31, 9.53, 9.76,
    ),
}

_SI_MULTIPLIERS: dict[str, float] = {
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "µ": 1e-6,
    "μ": 1e-6,
    "m": 1e-3,
    "": 1.0,
    "r": 1.0,
    "Ω": 1.0,
    "ω": 1.0,
    "k": 1e3,
    "K": 1e3,
    "M": 1e6,
    "meg": 1e6,
    "G": 1e9,
}

# Infix notation such as 4k7, 4R7, 1M5, 2u2, 100n, 4n7
_INFIX_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+)\s*([pnuµμrRkKMG])\s*(\d+)(?![A-Za-z0-9])"
)
# Standard value + optional SI prefix + optional unit word
_VALUE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])([+-]?\d+(?:[.,]\d+)?(?:e[+-]?\d+)?)\s*"
    r"(meg|[pnuµμmkKMGrRΩω])?\s*"
    r"(ohms?|Ω|ω|farads?|f|hz|v|volts?|a|amps?)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class StockComponentMatch:
    item_id: int
    code: str
    name: str
    value_num: float
    value_formatted: str
    raw_value: str
    package: str
    total_quantity: float
    unit: str
    location_name: str
    location_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ESeriesStockService:
    """Engineering SI parser, IEC 60063 E-series solver, and read-only inventory passive matcher."""

    @staticmethod
    def normalize_series(series: str | None, default: str = "E24") -> str:
        key = (series or default).strip().upper()
        return key if key in E_SERIES_MANTISSAS else default

    @staticmethod
    def parse_engineering_value(
        raw: Any,
        *,
        kind: Literal["resistance", "capacitance", "frequency", "voltage", "current", "generic"] = "generic",
    ) -> float | None:
        """
        Parse flexible user or item attribute strings (Postel's Law):
        '4.7k', '4k7', '4,7 kΩ', '470R', '0R', '100nF', '0.1 µF', '2u2', '1.5 MHz', '20mA'.
        """
        if raw is None or isinstance(raw, bool):
            return None
        if isinstance(raw, (int, float)):
            val = float(raw)
            return val if math.isfinite(val) else None

        text = str(raw).strip()
        if not text:
            return None

        # Strip tolerance/power/voltage tails when extracting primary resistance/capacitance from item attributes
        # e.g., "4.7 kΩ ±1% 1/4W" or "100nF 50V X7R 0805"
        clean = text.replace("±", " ").split("/")[0]
        # Exclude common SMD package tokens so "0805" or "0603" or "1206" isn't mistaken for ohms/farads
        clean_no_pkg = re.sub(
            r"\b(0201|0402|0603|0805|1206|1210|1812|2010|2512|SOT-\d+|SOIC-\d+|DIP-\d+|TO-\d+)\b",
            " ",
            clean,
            flags=re.IGNORECASE,
        )

        # 1. Check infix notation like 4k7, 4R7, 2u2, 4n7
        infix_m = _INFIX_RE.search(clean_no_pkg)
        if infix_m:
            whole, prefix_ch, frac = infix_m.groups()
            if kind == "resistance" and prefix_ch in ("p", "n", "u", "µ", "μ"):
                pass
            elif kind == "capacitance" and prefix_ch in ("r", "R", "k", "K", "G"):
                pass
            else:
                mult_key = "M" if prefix_ch == "M" else ("k" if prefix_ch in ("k", "K") else prefix_ch)
                mult = _SI_MULTIPLIERS.get(mult_key, 1.0)
                num = float(f"{whole}.{frac}") * mult
                return num if math.isfinite(num) else None

        # 2. Scan candidate value tokens and pick the first unit-compatible token
        for m in _VALUE_TOKEN_RE.finditer(clean_no_pkg):
            num_str, prefix_raw, unit_raw = m.groups()
            try:
                base_num = float(num_str.replace(",", "."))
            except ValueError:
                continue
            if not math.isfinite(base_num):
                continue

            prefix = prefix_raw or ""
            unit_low = (unit_raw or "").lower()

            # Disambiguate 'm' vs 'M'
            if prefix.lower() == "meg":
                mult = 1e6
            elif prefix == "M":
                # In resistance/frequency, uppercase 'M' is Mega (1e6); in capacitance "100mF" is milli (1e-3)
                mult = 1e-3 if (kind == "capacitance" and unit_low.startswith("f")) else 1e6
            elif prefix == "m":
                # For resistors, "10mΩ" is milli-ohm, whereas bare "1m" typed casually by makers often means 1 MΩ unless unit is Ω/A/V
                if kind == "resistance" and not unit_low:
                    mult = 1e6
                else:
                    mult = 1e-3
            elif prefix in ("k", "K"):
                mult = 1e3
            elif prefix in ("r", "R", "Ω", "ω"):
                mult = 1.0
            elif prefix in ("u", "U", "µ", "μ"):
                mult = 1e-6
            elif prefix in ("n", "N"):
                mult = 1e-9
            elif prefix in ("p", "P"):
                mult = 1e-12
            elif prefix in ("g", "G"):
                mult = 1e9
            else:
                mult = 1.0

            # Filter mismatched secondary tokens on item descriptions (e.g. "50V" on a capacitor, or "25%" tolerance)
            after_pos = m.end()
            trailing_ch = clean_no_pkg[after_pos : after_pos + 1]
            if trailing_ch == "%":
                continue
            if kind == "capacitance":
                if unit_low in ("v", "volt", "volts", "ohm", "ohms", "Ω", "ω", "hz", "a", "amp", "amps"):
                    continue
                # Bare integer without capacitance prefix/unit on a capacitor string (e.g. "50") is rarely Farads
                if not prefix and not unit_low and len(clean_no_pkg.split()) > 1:
                    continue
            elif kind == "resistance":
                if unit_low in ("v", "volt", "volts", "f", "farad", "farads", "hz", "a", "amp", "amps"):
                    continue
                if prefix in ("p", "P", "n", "N", "u", "U", "µ", "μ"):
                    continue

            return base_num * mult

        return None

    @staticmethod
    def format_ohms(ohms: float) -> str:
        if ohms <= 0:
            return "0 Ω"
        if ohms >= 1e6:
            v = ohms / 1e6
            return f"{v:.3g} MΩ"
        if ohms >= 1e3:
            v = ohms / 1e3
            return f"{v:.3g} kΩ"
        if ohms >= 1.0:
            return f"{ohms:.3g} Ω"
        return f"{ohms * 1e3:.3g} mΩ"

    @staticmethod
    def format_farads(farads: float) -> str:
        if farads <= 0:
            return "0 F"
        if farads >= 1e-3:
            return f"{farads * 1e3:.3g} mF"
        if farads >= 1e-6:
            return f"{farads * 1e6:.3g} µF"
        if farads >= 1e-9:
            return f"{farads * 1e9:.3g} nF"
        return f"{farads * 1e12:.3g} pF"

    @staticmethod
    def format_frequency(hz: float) -> str:
        if hz <= 0:
            return "0 Hz"
        if hz >= 1e6:
            return f"{hz / 1e6:.4g} MHz"
        if hz >= 1e3:
            return f"{hz / 1e3:.4g} kHz"
        return f"{hz:.4g} Hz"

    @classmethod
    def generate_eseries_values(
        cls,
        series: str = "E24",
        *,
        min_val: float = 1.0,
        max_val: float = 1e7,
    ) -> list[float]:
        norm = cls.normalize_series(series)
        mantissas = E_SERIES_MANTISSAS[norm]
        min_exp = int(math.floor(math.log10(max(min_val, 1e-15))))
        max_exp = int(math.ceil(math.log10(max(max_val, min_val))))
        values: list[float] = []
        for exp in range(min_exp, max_exp + 1):
            scale = 10.0 ** exp
            for m in mantissas:
                # Round neatly to avoid float artifacts like 4700.000000000001
                sig = 3 if norm in ("E48", "E96") else 2
                val = float(f"{m * scale:.{sig}g}")
                if min_val * 0.9999 <= val <= max_val * 1.0001:
                    values.append(val)
        return sorted(set(values))

    @classmethod
    def nearest_eseries(
        cls,
        target: float,
        series: str = "E24",
        *,
        direction: Literal["nearest", "up", "down"] = "nearest",
    ) -> float:
        if target <= 0:
            return 0.0
        candidates = cls.generate_eseries_values(
            series,
            min_val=target / 100.0,
            max_val=target * 100.0,
        )
        if not candidates:
            return target
        if direction == "up":
            above = [c for c in candidates if c >= target * 0.9999]
            return above[0] if above else candidates[-1]
        if direction == "down":
            below = [c for c in candidates if c <= target * 1.0001]
            return below[-1] if below else candidates[0]
        return min(candidates, key=lambda c: abs(math.log(c / target)))

    @classmethod
    async def list_in_stock_passives(
        cls,
        session: AsyncSession,
        kind: Literal["resistor", "capacitor"],
    ) -> list[StockComponentMatch]:
        """Read-only lookup of in-stock Resistors or Capacitors with parsed engineering values."""
        cats = list((await session.execute(select(Category))).scalars().all())
        cat_by_id = {c.id: c for c in cats if c.id is not None}

        def _cat_trail_text(cid: int | None) -> str:
            parts: list[str] = []
            cur = cat_by_id.get(cid) if cid is not None else None
            seen: set[int] = set()
            while cur and cur.id is not None and cur.id not in seen:
                seen.add(cur.id)
                parts.append(f"{cur.slug} {cur.name_en} {cur.name_de or ''}")
                cur = cat_by_id.get(cur.parent_id) if cur.parent_id is not None else None
            return " ".join(parts).lower()

        items = list(
            (
                await session.execute(
                    select(Item).where(Item.plugin_type == "electronics")
                )
            )
            .scalars()
            .all()
        )
        if not items:
            return []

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

        matches: list[StockComponentMatch] = []
        parse_kind: Literal["resistance", "capacitance"] = (
            "resistance" if kind == "resistor" else "capacitance"
        )

        for item in items:
            if item.id is None:
                continue
            item_stocks = stocks_by_item.get(item.id, [])
            loc_qty = sum(float(st.quantity or 0.0) for st, _ in item_stocks)
            unassigned_qty = float(item.unassigned_quantity or 0.0)
            total_qty = loc_qty + max(0.0, unassigned_qty)
            if total_qty <= 0:
                continue

            attrs = item.attributes or {}
            comp_cls = str(attrs.get("component_class") or "").lower()
            cat_text = _cat_trail_text(item.category_id)
            name_low = (item.name or "").lower()

            if kind == "resistor":
                is_match = (
                    "resistor" in comp_cls
                    or "resistor" in cat_text
                    or "widerst" in cat_text
                    or any(w in name_low for w in ("resistor", "widerstand", "ohm", "kΩ", "kohm"))
                )
                # Exclude potentiometers/trimmers only if completely unparsed, otherwise fixed + trimmers are helpful
            else:
                is_match = (
                    "capacitor" in comp_cls
                    or "capacitor" in cat_text
                    or "kondensator" in cat_text
                    or any(w in name_low for w in ("capacitor", "kondensator", "mlcc", "elko", "nf", "uf", "µf", "pf"))
                )

            if not is_match:
                continue

            raw_val = str(attrs.get("value") or "").strip()
            parsed = cls.parse_engineering_value(raw_val, kind=parse_kind) if raw_val else None
            if parsed is None:
                parsed = cls.parse_engineering_value(item.name, kind=parse_kind)
            if parsed is None or parsed <= 0:
                continue

            # Sanity bounds
            if kind == "resistor" and not (0.001 <= parsed <= 1e10):
                continue
            if kind == "capacitor" and not (1e-13 <= parsed <= 100.0):
                continue

            # Pick primary location with highest stock
            if item_stocks:
                best_st, best_loc = max(item_stocks, key=lambda pair: float(pair[0].quantity or 0.0))
                loc_name = best_loc.name
                loc_code = best_loc.code or ""
            else:
                loc_name = "Unassigned"
                loc_code = ""

            formatted = (
                cls.format_ohms(parsed)
                if kind == "resistor"
                else cls.format_farads(parsed)
            )
            matches.append(
                StockComponentMatch(
                    item_id=item.id,
                    code=item.code or f"ITM-{item.id}",
                    name=item.name,
                    value_num=parsed,
                    value_formatted=formatted,
                    raw_value=raw_val or formatted,
                    package=str(attrs.get("package") or attrs.get("footprint") or ""),
                    total_quantity=total_qty,
                    unit=item.unit or "pcs",
                    location_name=loc_name,
                    location_code=loc_code,
                )
            )

        matches.sort(key=lambda m: (m.value_num, -m.total_quantity))
        return matches

    @staticmethod
    def find_matching_stock(
        stock_items: list[StockComponentMatch],
        target_value: float,
        *,
        rel_tolerance: float = 0.025,
    ) -> list[StockComponentMatch]:
        """Return in-stock items within relative tolerance (default ±2.5%) of target_value."""
        if target_value <= 0:
            return []
        hits = [
            item
            for item in stock_items
            if abs(item.value_num - target_value) / target_value <= rel_tolerance
        ]
        hits.sort(
            key=lambda item: (
                abs(item.value_num - target_value) / target_value,
                -item.total_quantity,
            )
        )
        return hits
