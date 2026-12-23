from __future__ import annotations

import colorsys
import re

from plugins.filament.schema import normalize_hex

COLOR_GROUPS: tuple[str, ...] = (
    "white",
    "gray",
    "black",
    "red",
    "orange",
    "yellow",
    "green",
    "cyan",
    "blue",
    "purple",
    "pink",
    "brown",
)

COLOR_GROUP_META: dict[str, dict[str, object]] = {
    "white": {
        "swatch": "#F8FAFC",
        "en": "White",
        "de": "Weiß",
        "aliases": ("white", "weiß", "weiss", "ivory", "elfenbein"),
    },
    "gray": {
        "swatch": "#94A3B8",
        "en": "Gray",
        "de": "Grau",
        "aliases": ("gray", "grey", "grau", "silver", "silber"),
    },
    "black": {
        "swatch": "#18181B",
        "en": "Black",
        "de": "Schwarz",
        "aliases": ("black", "schwarz", "charcoal", "anthrazit"),
    },
    "red": {
        "swatch": "#EF4444",
        "en": "Red",
        "de": "Rot",
        "aliases": ("red", "rot", "crimson", "karmin"),
    },
    "orange": {
        "swatch": "#F97316",
        "en": "Orange",
        "de": "Orange",
        "aliases": ("orange",),
    },
    "yellow": {
        "swatch": "#EAB308",
        "en": "Yellow",
        "de": "Gelb",
        "aliases": ("yellow", "gelb", "gold"),
    },
    "green": {
        "swatch": "#22C55E",
        "en": "Green",
        "de": "Grün",
        "aliases": ("green", "grün", "gruen", "lime", "olive", "oliv", "mint"),
    },
    "cyan": {
        "swatch": "#06B6D4",
        "en": "Cyan",
        "de": "Türkis",
        "aliases": ("cyan", "türkis", "turkis", "teal", "aqua"),
    },
    "blue": {
        "swatch": "#3B82F6",
        "en": "Blue",
        "de": "Blau",
        "aliases": ("blue", "blau", "navy", "cobalt", "kobalt"),
    },
    "purple": {
        "swatch": "#A855F7",
        "en": "Purple",
        "de": "Lila",
        "aliases": ("purple", "lila", "violett", "violet"),
    },
    "pink": {
        "swatch": "#EC4899",
        "en": "Pink",
        "de": "Rosa",
        "aliases": ("pink", "rosa", "magenta", "fuchsia"),
    },
    "brown": {
        "swatch": "#B47A3C",
        "en": "Brown",
        "de": "Braun",
        "aliases": ("brown", "braun", "wood", "holz", "beige", "bronze", "copper", "kupfer"),
    },
}

_BROWN_NAME_KEYWORDS: tuple[str, ...] = (
    "wood",
    "holz",
    "beige",
    "brown",
    "braun",
    "walnut",
    "nussbaum",
    "oak",
    "eiche",
    "mahogany",
    "mahagoni",
    "cork",
    "kork",
    "tan",
    "sand",
    "taupe",
    "khaki",
    "bronze",
    "copper",
    "kupfer",
    "espresso",
    "chocolate",
    "schoko",
    "caramel",
    "karamell",
    "kraft",
)

_NAME_KEYWORD_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("brown", _BROWN_NAME_KEYWORDS),
    ("white", ("white", "weiß", "weiss", "ivory", "elfenbein", "cream", "creme")),
    ("black", ("black", "schwarz", "anthrazit", "charcoal", "ebony", "carbon")),
    ("gray", ("gray", "grey", "grau", "silver", "silber", "ash", "slate")),
    ("red", ("red", "rot", "crimson", "scarlet", "ruby", "burgundy", "bordeaux")),
    ("orange", ("orange", "terracotta", "coral", "peach", "apricot")),
    ("yellow", ("yellow", "gelb", "gold", "amber", "lemon", "zitrone")),
    ("green", ("green", "grün", "gruen", "lime", "olive", "oliv", "mint", "jade", "emerald")),
    ("cyan", ("cyan", "türkis", "turkis", "teal", "aqua", "turquoise")),
    ("blue", ("blue", "blau", "navy", "cobalt", "kobalt", "sapphire", "indigo")),
    ("purple", ("purple", "lila", "violett", "violet", "lavender", "lavendel", "plum")),
    ("pink", ("pink", "rosa", "magenta", "fuchsia", "rose")),
)


def _match_name_keyword(color_name: str | None, keywords: tuple[str, ...]) -> bool:
    clean = re.sub(r"[^a-z0-9äöüß]+", " ", (color_name or "").strip().lower()).strip()
    if not clean:
        return False
    tokens = clean.split()
    return any(kw in tokens or kw in clean for kw in keywords)


def classify_color_group(
    color_hex: str | None,
    color_name: str | None = None,
) -> str | None:
    """Classify a filament color into one of the 12 fixed color groups via RGB->HSL + name fallbacks."""
    norm_hex = normalize_hex(color_hex)

    if norm_hex is None:
        for group, keywords in _NAME_KEYWORD_GROUPS:
            if _match_name_keyword(color_name, keywords):
                return group
        return None

    r = int(norm_hex[1:3], 16) / 255.0
    g = int(norm_hex[3:5], 16) / 255.0
    b = int(norm_hex[5:7], 16) / 255.0
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    hue = (h * 360.0) % 360.0
    sat = s * 100.0
    light = l * 100.0

    # Wood / beige / brown keyword override for warm/neutral tones
    if _match_name_keyword(color_name, _BROWN_NAME_KEYWORDS):
        if sat < 65.0 or (10.0 <= hue <= 65.0) or light < 50.0:
            return "brown"

    # Achromatic / near-achromatic colors
    if light <= 13.0 or (sat < 14.0 and light <= 18.0):
        return "black"
    if light >= 90.0 or (sat < 14.0 and light >= 82.0):
        return "white"
    if sat < 14.0:
        return "gray"

    # Pink / light rose check before red
    if (hue >= 330.0 or hue < 15.0) and light >= 68.0:
        return "pink"

    # Brown check (dark or muted warm hues in red-orange to yellow-orange range)
    if 10.0 <= hue < 48.0 and (light < 42.0 or (sat < 65.0 and light < 75.0)):
        return "brown"

    # Chromatic hue bands
    if hue < 15.0 or hue >= 345.0:
        return "red"
    if hue < 42.0:
        return "orange"
    if hue < 72.0:
        return "yellow"
    if hue < 162.0:
        return "green"
    if hue < 205.0:
        return "cyan"
    if hue < 258.0:
        return "blue"
    if hue < 312.0:
        return "purple"
    return "pink"


def get_color_group_label(group: str, locale: str = "de") -> str:
    meta = COLOR_GROUP_META.get(group)
    if not meta:
        return group
    lang = "de" if (locale or "").lower().startswith("de") else "en"
    return str(meta.get(lang) or meta.get("en") or group)


def get_color_group_swatch(group: str) -> str:
    meta = COLOR_GROUP_META.get(group)
    if not meta:
        return "#94A3B8"
    return str(meta.get("swatch") or "#94A3B8")


def get_color_group_search_terms(group: str | None) -> list[str]:
    if not group:
        return []
    meta = COLOR_GROUP_META.get(group)
    if not meta:
        return [group]
    aliases = meta.get("aliases") or ()
    return [group, *[str(a) for a in aliases]]
