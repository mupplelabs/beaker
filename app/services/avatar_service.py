from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import math
from pathlib import Path
import re
from typing import Any
import uuid
import xml.etree.ElementTree as ET

from markupsafe import Markup
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import get_settings

MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB for raster uploads (PNG, JPEG, WebP)
MAX_AVATAR_SVG_BYTES = 256 * 1024  # 256 KB for vector SVG icon uploads
AVATAR_EDGE_PX = 256
VALID_AVATAR_TYPES: tuple[str, ...] = ("initials", "preset", "upload", "upload_svg")
ALLOWED_AVATAR_PIL_FORMATS: frozenset[str] = frozenset({"PNG", "JPEG", "WEBP"})

_EXT_TO_MEDIA_TYPE: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


class AvatarValidationError(ValueError):
    """Raised when an avatar upload, SVG icon, preset, or accent color fails validation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AvatarPreset:
    id: str
    i18n_key: str
    svg_inner: str


@dataclass(frozen=True)
class AvatarColorSwatch:
    id: str
    hex_value: str | None  # None = Theme Default (currentColor)
    i18n_key: str


# 9 locally bundled flat workshop SVG presets using currentColor (Account first + 8 tools)
AVATAR_PRESETS: tuple[AvatarPreset, ...] = (
    AvatarPreset(
        id="account",
        i18n_key="profile.preset_account",
        svg_inner=(
            '<circle cx="12" cy="8" r="4"/>'
            '<path d="M20 21a8 8 0 0 0-16 0"/>'
        ),
    ),
    AvatarPreset(
        id="soldering_iron",
        i18n_key="profile.preset_soldering_iron",
        svg_inner=(
            '<path d="m14.5 5.5 4 4"/>'
            '<path d="m4 20 3.5-1 11-11a1.8 1.8 0 0 0-2.5-2.5l-11 11L4 20Z"/>'
            '<path d="m12 8 4 4"/>'
            '<path d="M18.5 3.5c1.2-1 2.8-.5 2.5 1s-1.5 1.8-1.5 1.8"/>'
        ),
    ),
    AvatarPreset(
        id="microchip",
        i18n_key="profile.preset_microchip",
        svg_inner=(
            '<rect x="6" y="6" width="12" height="12" rx="2"/>'
            '<rect x="9.5" y="9.5" width="5" height="5" rx="0.8"/>'
            '<path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>'
        ),
    ),
    AvatarPreset(
        id="gear",
        i18n_key="profile.preset_gear",
        svg_inner=(
            '<circle cx="12" cy="12" r="3.2"/>'
            '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
            "a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09"
            "a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06"
            "a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09"
            "a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06"
            "a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09"
            "a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06"
            "a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09"
            'a1.65 1.65 0 0 0-1.51 1Z"/>'
        ),
    ),
    AvatarPreset(
        id="nozzle_3d",
        i18n_key="profile.preset_nozzle_3d",
        svg_inner=(
            '<path d="M7 3h10v5H7z"/>'
            '<path d="M6 8h12v3H6z"/>'
            '<path d="m8 11 2.5 5h3L16 11"/>'
            '<path d="M12 16v3"/>'
            '<path d="M5 21h14"/>'
        ),
    ),
    AvatarPreset(
        id="oscilloscope",
        i18n_key="profile.preset_oscilloscope",
        svg_inner=(
            '<rect x="2.5" y="4.5" width="19" height="15" rx="2"/>'
            '<path d="M5.5 12h2l1.6-3.5 2.4 7 1.8-3.5H15"/>'
            '<path d="M17.5 8.5h1M17.5 12h1M17.5 15.5h1"/>'
        ),
    ),
    AvatarPreset(
        id="connector",
        i18n_key="profile.preset_connector",
        svg_inner=(
            '<path d="M9 3v4M15 3v4"/>'
            '<path d="M6.5 7h11v4.5a5.5 5.5 0 0 1-5.5 5.5 5.5 5.5 0 0 1-5.5-5.5V7Z"/>'
            '<path d="M12 17v4"/>'
        ),
    ),
    AvatarPreset(
        id="multimeter",
        i18n_key="profile.preset_multimeter",
        svg_inner=(
            '<rect x="5" y="2.5" width="14" height="19" rx="2"/>'
            '<rect x="7.5" y="5" width="9" height="4.5" rx="0.8"/>'
            '<circle cx="12" cy="14.5" r="2.8"/>'
            '<path d="m12 14.5 1.4-1.4"/>'
        ),
    ),
    AvatarPreset(
        id="beaker_flask",
        i18n_key="profile.preset_beaker_flask",
        svg_inner=(
            '<path d="M9 3h6"/>'
            '<path d="M10 3v4.4L5.4 16.5A2.5 2.5 0 0 0 7.6 20h8.8a2.5 2.5 0 0 0 2.2-3.5L14 7.4V3"/>'
            '<path d="M7 15h10"/>'
        ),
    ),
)

AVATAR_ACCENT_SWATCHES: tuple[AvatarColorSwatch, ...] = (
    AvatarColorSwatch(id="default", hex_value=None, i18n_key="profile.swatch_default"),
    AvatarColorSwatch(id="blue", hex_value="#2563EB", i18n_key="profile.swatch_blue"),
    AvatarColorSwatch(id="emerald", hex_value="#059669", i18n_key="profile.swatch_emerald"),
    AvatarColorSwatch(id="amber", hex_value="#D97706", i18n_key="profile.swatch_amber"),
    AvatarColorSwatch(id="crimson", hex_value="#DC2626", i18n_key="profile.swatch_crimson"),
    AvatarColorSwatch(id="violet", hex_value="#7C3AED", i18n_key="profile.swatch_violet"),
    AvatarColorSwatch(id="cyan", hex_value="#0891B2", i18n_key="profile.swatch_cyan"),
)

_PRESETS_BY_ID: dict[str, AvatarPreset] = {p.id: p for p in AVATAR_PRESETS}
_SWATCHES_BY_ID: dict[str, AvatarColorSwatch] = {s.id: s for s in AVATAR_ACCENT_SWATCHES}
_SWATCHES_BY_HEX: dict[str, AvatarColorSwatch] = {
    s.hex_value.upper(): s for s in AVATAR_ACCENT_SWATCHES if s.hex_value
}

# --- Strict SVG Sanitization Allowlists & Patterns ---
_UNSAFE_XML_DECL_RE = re.compile(r"<!ENTITY\b|<!DOCTYPE[^>]*\[", re.IGNORECASE | re.DOTALL)
_HARMLESS_DOCTYPE_RE = re.compile(r"<!DOCTYPE\s+svg\b[^>]*>", re.IGNORECASE)
_SAFE_SVG_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_SAFE_INTERNAL_URL_REF_RE = re.compile(r"^url\(#[A-Za-z][A-Za-z0-9_.-]{1,63}\)$")
_NUMERIC_DIM_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px|pt)?\s*$", re.IGNORECASE)
_DISALLOWED_ATTR_VALUE_RE = re.compile(
    r"(?:javascript\s*:|vbscript\s*:|data\s*:|https?\s*:|//|<|>|expression\s*\(|@import)",
    re.IGNORECASE,
)

_SVG_FORBIDDEN_ERROR_TAGS: frozenset[str] = frozenset({"script"})
_SVG_DRAWABLE_TAGS: dict[str, str] = {
    "path": "path",
    "circle": "circle",
    "ellipse": "ellipse",
    "rect": "rect",
    "line": "line",
    "polyline": "polyline",
    "polygon": "polygon",
}
_SVG_CONTAINER_TAGS: dict[str, str] = {
    "g": "g",
    "defs": "defs",
    "clippath": "clipPath",
    "mask": "mask",
}
_SVG_STYLE_PROPS: dict[str, str] = {
    "fill": "fill",
    "stroke": "stroke",
    "stroke-width": "stroke-width",
    "stroke-linecap": "stroke-linecap",
    "stroke-linejoin": "stroke-linejoin",
    "stroke-miterlimit": "stroke-miterlimit",
    "stroke-dasharray": "stroke-dasharray",
    "stroke-dashoffset": "stroke-dashoffset",
    "stroke-opacity": "stroke-opacity",
    "fill-opacity": "fill-opacity",
    "fill-rule": "fill-rule",
    "clip-rule": "clip-rule",
    "opacity": "opacity",
}
_SVG_ALLOWED_ATTRS: dict[str, str] = {
    **_SVG_STYLE_PROPS,
    "d": "d",
    "points": "points",
    "x": "x",
    "y": "y",
    "x1": "x1",
    "y1": "y1",
    "x2": "x2",
    "y2": "y2",
    "cx": "cx",
    "cy": "cy",
    "r": "r",
    "rx": "rx",
    "ry": "ry",
    "width": "width",
    "height": "height",
    "transform": "transform",
    "pathlength": "pathLength",
    "vector-effect": "vector-effect",
    "id": "id",
    "clip-path": "clip-path",
    "mask": "mask",
    "clippathunits": "clipPathUnits",
    "maskunits": "maskUnits",
    "maskcontentunits": "maskContentUnits",
}

# Small in-process cache for inline rendering of already-sanitized uploaded SVGs:
# filename -> (mtime_ns, root_attrs_dict, inner_markup)
_UPLOADED_SVG_RENDER_CACHE: dict[str, tuple[int, dict[str, str], str]] = {}


def _xml_local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    if ":" in tag:
        return tag.split(":", 1)[1]
    return tag


def _attr_local_and_ns(raw_key: str) -> tuple[str, str]:
    if raw_key.startswith("{") and "}" in raw_key:
        ns, local = raw_key[1:].split("}", 1)
        return local, ns
    if ":" in raw_key:
        prefix, local = raw_key.split(":", 1)
        return local, prefix
    return raw_key, ""


def _parse_valid_viewbox(raw_vb: str | None) -> str | None:
    if not raw_vb:
        return None
    parts = [p for p in re.split(r"[\s,]+", raw_vb.strip()) if p]
    if len(parts) != 4:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if not all(math.isfinite(n) for n in nums):
        return None
    if nums[2] <= 0 or nums[3] <= 0:
        return None
    formatted = [f"{n:g}" for n in nums]
    return " ".join(formatted)


def _extract_presentation_attrs(elem: ET.Element) -> dict[str, str]:
    """Extract safe presentation attributes (including inline style declarations) with currentColor normalization."""
    raw_map: dict[str, str] = {}

    # 1. Parse inline style="fill:none;stroke:#000;..." first so explicit XML attributes override it
    for raw_k, raw_v in elem.attrib.items():
        local_k, ns = _attr_local_and_ns(raw_k)
        if not ns and local_k.lower() == "style" and raw_v:
            for decl in raw_v.split(";"):
                if ":" not in decl:
                    continue
                prop_name, prop_val = decl.split(":", 1)
                canon = _SVG_STYLE_PROPS.get(prop_name.strip().lower())
                clean_val = prop_val.strip()
                if canon and clean_val and not _DISALLOWED_ATTR_VALUE_RE.search(clean_val):
                    raw_map[canon] = clean_val

    # 2. Inspect explicit element attributes
    for raw_k, raw_v in elem.attrib.items():
        local_k, ns = _attr_local_and_ns(raw_k)
        low_k = local_k.lower()
        if low_k.startswith("on") or low_k in ("style", "href", "src", "xmlns"):
            continue
        if ns:
            # Drop all namespaced attributes (xlink:href, inkscape:*, sodipodi:*, xml:*, etc.)
            continue
        canon = _SVG_ALLOWED_ATTRS.get(low_k)
        if not canon:
            continue
        clean_val = (raw_v or "").strip()
        if not clean_val or _DISALLOWED_ATTR_VALUE_RE.search(clean_val):
            continue
        raw_map[canon] = clean_val

    # 3. Validate & normalize specific attributes (currentColor enforcement, safe IDs, safe internal url(#...))
    sanitized: dict[str, str] = {}
    for attr_name, val in raw_map.items():
        if attr_name in ("fill", "stroke"):
            low_v = val.lower()
            if low_v in ("none", "transparent"):
                sanitized[attr_name] = "none"
            elif low_v.startswith("url("):
                # Replace external/gradient paint server references with currentColor for clean monochrome tinting
                sanitized[attr_name] = "currentColor"
            else:
                sanitized[attr_name] = "currentColor"
        elif attr_name == "id":
            if _SAFE_SVG_ID_RE.match(val):
                sanitized[attr_name] = val
        elif attr_name in ("clip-path", "mask"):
            if _SAFE_INTERNAL_URL_REF_RE.match(val):
                sanitized[attr_name] = val
        else:
            sanitized[attr_name] = val

    return sanitized


class AvatarService:
    """Persistent user avatar validation, 256x256 raster scaling, sanitized SVG icon uploads, presets, and accent colors."""

    @classmethod
    def list_presets(cls) -> tuple[AvatarPreset, ...]:
        return AVATAR_PRESETS

    @classmethod
    def list_color_swatches(cls) -> tuple[AvatarColorSwatch, ...]:
        return AVATAR_ACCENT_SWATCHES

    @classmethod
    def get_preset(cls, preset_id: str | None) -> AvatarPreset | None:
        if not preset_id:
            return None
        return _PRESETS_BY_ID.get(preset_id.strip().lower())

    @classmethod
    def validate_preset_id(cls, preset_id: str | None) -> str:
        preset = cls.get_preset(preset_id)
        if preset is None:
            raise AvatarValidationError("invalid_preset", "Unknown workshop avatar preset.")
        return preset.id

    @classmethod
    def validate_avatar_color(cls, raw_color: str | None) -> str | None:
        """Validate a user-selected SVG accent color against the curated workshop palette."""
        clean = (raw_color or "").strip()
        if not clean or clean.lower() in ("default", "none", "null", "currentcolor"):
            return None
        by_id = _SWATCHES_BY_ID.get(clean.lower())
        if by_id is not None:
            return by_id.hex_value
        by_hex = _SWATCHES_BY_HEX.get(clean.upper())
        if by_hex is not None:
            return by_hex.hex_value
        raise AvatarValidationError("invalid_color", "Unsupported avatar accent color.")

    @classmethod
    def normalize_stored_avatar_color(cls, raw_color: Any) -> str | None:
        if raw_color is None:
            return None
        try:
            return cls.validate_avatar_color(str(raw_color))
        except AvatarValidationError:
            return None

    @classmethod
    def is_file_avatar_type(cls, avatar_type: str | None) -> bool:
        return (avatar_type or "").strip().lower() in ("upload", "upload_svg", "svg")

    @classmethod
    def is_svg_avatar_type(cls, avatar_type: str | None) -> bool:
        return (avatar_type or "").strip().lower() in ("preset", "upload_svg", "svg")

    @classmethod
    def render_preset_svg(cls, preset_id: str | None, size: int = 20) -> Markup:
        preset = cls.get_preset(preset_id) or AVATAR_PRESETS[0]
        px = max(12, min(96, int(size)))
        return Markup(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{px}" height="{px}" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" '
            f'stroke-linecap="round" stroke-linejoin="round" class="beaker-avatar-svg" '
            f'data-avatar-preset-icon="{preset.id}" aria-hidden="true">{preset.svg_inner}</svg>'
        )

    @classmethod
    def sanitize_svg_avatar(cls, raw_bytes: bytes) -> str:
        """Strictly validate and sanitize an uploaded SVG icon for currentColor rendering."""
        if not raw_bytes:
            raise AvatarValidationError("empty", "Avatar file must not be empty.")
        if len(raw_bytes) > MAX_AVATAR_SVG_BYTES:
            raise AvatarValidationError(
                "svg_too_large",
                "SVG icon exceeds the maximum size of 256 KB.",
            )

        try:
            xml_text = raw_bytes.decode("utf-8-sig").strip()
        except UnicodeDecodeError as exc:
            raise AvatarValidationError("invalid_svg", "SVG file must be valid UTF-8 XML.") from exc

        if not xml_text:
            raise AvatarValidationError("empty", "Avatar file must not be empty.")

        if _UNSAFE_XML_DECL_RE.search(xml_text):
            raise AvatarValidationError(
                "unsafe_svg",
                "SVG contains disallowed XML entities or DTD declarations.",
            )

        cleaned_xml_input = _HARMLESS_DOCTYPE_RE.sub("", xml_text)

        try:
            root = ET.fromstring(cleaned_xml_input)
        except ET.ParseError as exc:
            raise AvatarValidationError("invalid_svg", "Invalid or malformed SVG file.") from exc

        if _xml_local_name(root.tag).lower() != "svg":
            raise AvatarValidationError("invalid_svg", "Root XML element must be <svg>.")

        # Reject <script> anywhere in the tree explicitly
        for node in root.iter():
            local = _xml_local_name(node.tag).lower()
            if local in _SVG_FORBIDDEN_ERROR_TAGS:
                raise AvatarValidationError(
                    "unsafe_svg",
                    "SVG files containing <script> tags are not allowed.",
                )

        # Resolve safe viewBox
        raw_vb: str | None = None
        raw_w: str | None = None
        raw_h: str | None = None
        for k, v in root.attrib.items():
            lk, ns = _attr_local_and_ns(k)
            if ns:
                continue
            if lk.lower() == "viewbox":
                raw_vb = v
            elif lk.lower() == "width":
                raw_w = v
            elif lk.lower() == "height":
                raw_h = v

        view_box = _parse_valid_viewbox(raw_vb)
        if view_box is None and raw_w and raw_h:
            mw = _NUMERIC_DIM_RE.match(raw_w)
            mh = _NUMERIC_DIM_RE.match(raw_h)
            if mw and mh:
                fw, fh = float(mw.group(1)), float(mh.group(1))
                if fw > 0 and fh > 0:
                    view_box = f"0 0 {fw:g} {fh:g}"
        if view_box is None:
            view_box = "0 0 24 24"

        root_pres = _extract_presentation_attrs(root)
        root_fill = "none" if root_pres.get("fill") == "none" else "currentColor"
        clean_root_attrs: dict[str, str] = {
            "xmlns": "http://www.w3.org/2000/svg",
            "viewBox": view_box,
            "fill": root_fill,
        }
        if root_pres.get("stroke") == "currentColor":
            clean_root_attrs["stroke"] = "currentColor"
        for root_prop in ("stroke-width", "stroke-linecap", "stroke-linejoin", "fill-rule", "clip-rule"):
            if root_prop in root_pres:
                clean_root_attrs[root_prop] = root_pres[root_prop]

        clean_root = ET.Element("svg", clean_root_attrs)
        drawable_count = 0

        def _append_sanitized_children(src_parent: ET.Element, dst_parent: ET.Element) -> None:
            nonlocal drawable_count
            for child in list(src_parent):
                local = _xml_local_name(child.tag).lower()
                if not local:
                    continue
                if local == "a":
                    # Unwrap <a> links while dropping href/xlink:href/javascript: URLs
                    _append_sanitized_children(child, dst_parent)
                    continue
                if local in _SVG_DRAWABLE_TAGS:
                    canon_tag = _SVG_DRAWABLE_TAGS[local]
                    attrs = _extract_presentation_attrs(child)
                    # Require non-empty geometry for path/polygon/polyline
                    if canon_tag == "path" and not attrs.get("d"):
                        continue
                    if canon_tag in ("polygon", "polyline") and not attrs.get("points"):
                        continue
                    ET.SubElement(dst_parent, canon_tag, attrs)
                    drawable_count += 1
                elif local in _SVG_CONTAINER_TAGS:
                    canon_tag = _SVG_CONTAINER_TAGS[local]
                    attrs = _extract_presentation_attrs(child)
                    # Geometry coordinates make no sense on <g>/<defs>
                    for geom_only in ("d", "points", "cx", "cy", "r", "rx", "ry", "x1", "y1", "x2", "y2"):
                        attrs.pop(geom_only, None)
                    container_el = ET.SubElement(dst_parent, canon_tag, attrs)
                    _append_sanitized_children(child, container_el)
                    if len(container_el) == 0:
                        dst_parent.remove(container_el)
                # All other tags (<foreignObject>, <style>, <image>, <metadata>, etc.) are dropped

        _append_sanitized_children(root, clean_root)

        if drawable_count == 0:
            raise AvatarValidationError(
                "invalid_svg",
                "SVG file does not contain any valid vector paths or shapes.",
            )

        return ET.tostring(clean_root, encoding="unicode", method="xml")

    @classmethod
    def render_uploaded_svg(cls, filename: str | None, size: int = 20) -> Markup:
        """Render a stored, sanitized uploaded SVG inline so CSS currentColor & avatar_color apply cleanly."""
        resolved = cls.resolve_avatar_file(filename)
        if resolved is None:
            return cls.render_preset_svg("account", size=size)
        file_path, media_type = resolved
        if media_type != "image/svg+xml":
            return cls.render_preset_svg("account", size=size)

        px = max(12, min(96, int(size)))
        try:
            stat = file_path.stat()
            cache_key = file_path.name
            cached = _UPLOADED_SVG_RENDER_CACHE.get(cache_key)
            if cached is not None and cached[0] == stat.st_mtime_ns:
                root_attrs, inner_markup = cached[1], cached[2]
            else:
                sanitized_xml = cls.sanitize_svg_avatar(file_path.read_bytes())
                parsed = ET.fromstring(sanitized_xml)
                for node in parsed.iter():
                    node.tag = _xml_local_name(node.tag)
                root_attrs = {
                    k: v
                    for k, v in parsed.attrib.items()
                    if k in ("viewBox", "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "fill-rule", "clip-rule")
                }
                inner_markup = "".join(
                    ET.tostring(ch, encoding="unicode", method="xml") for ch in list(parsed)
                )
                if len(_UPLOADED_SVG_RENDER_CACHE) > 256:
                    _UPLOADED_SVG_RENDER_CACHE.clear()
                _UPLOADED_SVG_RENDER_CACHE[cache_key] = (stat.st_mtime_ns, root_attrs, inner_markup)
        except (OSError, ET.ParseError, AvatarValidationError):
            return cls.render_preset_svg("account", size=size)

        attr_parts = [
            'xmlns="http://www.w3.org/2000/svg"',
            f'width="{px}"',
            f'height="{px}"',
            f'viewBox="{root_attrs.get("viewBox", "0 0 24 24")}"',
            f'fill="{root_attrs.get("fill", "currentColor")}"',
        ]
        for opt_attr in ("stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "fill-rule", "clip-rule"):
            if opt_attr in root_attrs:
                attr_parts.append(f'{opt_attr}="{root_attrs[opt_attr]}"')
        attr_parts.append('class="beaker-avatar-svg"')
        attr_parts.append('data-avatar-uploaded-svg="true"')
        attr_parts.append('aria-hidden="true"')
        return Markup(f"<svg {' '.join(attr_parts)}>{inner_markup}</svg>")

    @classmethod
    def compute_initials(cls, display_name: str | None, username: str | None = None) -> str:
        source = (display_name or "").strip() or (username or "").strip()
        if not source:
            return "?"
        tokens = [
            "".join(ch for ch in part if ch.isalnum())
            for part in source.replace("_", " ").replace("-", " ").replace(".", " ").split()
        ]
        tokens = [tok for tok in tokens if tok]
        if len(tokens) >= 2:
            return (tokens[0][0] + tokens[-1][0]).upper()
        if len(tokens) == 1:
            return tokens[0][:2].upper()
        alnum = "".join(ch for ch in source if ch.isalnum())
        return (alnum[:2] or "?").upper()

    @classmethod
    def compute_tone_index(cls, seed: str | None) -> int:
        raw = (seed or "beaker").strip().lower().encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        return digest[0] % 6

    @classmethod
    def _looks_like_svg_upload(
        cls,
        raw_bytes: bytes,
        *,
        filename_hint: str = "",
        content_type: str = "",
    ) -> bool:
        ext = Path((filename_hint or "").strip()).suffix.lower()
        mime = (content_type or "").split(";")[0].strip().lower()
        if ext == ".svg" or mime == "image/svg+xml":
            return True
        head = raw_bytes[:512].lstrip()
        return head.startswith((b"<svg", b"<?xml", b"\xef\xbb\xbf<svg", b"\xef\xbb\xbf<?xml"))

    @classmethod
    def save_uploaded_svg(
        cls,
        user_id: int,
        raw_bytes: bytes,
        *,
        previous_filename: str | None = None,
    ) -> str:
        sanitized_svg = cls.sanitize_svg_avatar(raw_bytes)
        out_bytes = sanitized_svg.encode("utf-8")

        settings = get_settings()
        avatars_root = settings.avatars_dir.resolve()
        avatars_root.mkdir(parents=True, exist_ok=True)

        filename = f"u{int(user_id)}_{uuid.uuid4().hex[:12]}.svg"
        dest = (avatars_root / filename).resolve()
        if dest.parent != avatars_root:
            raise AvatarValidationError("invalid_format", "Invalid destination avatar filename.")
        dest.write_bytes(out_bytes)

        if previous_filename and previous_filename != filename:
            cls.delete_avatar_file(previous_filename)

        return filename

    @classmethod
    def save_uploaded_file(
        cls,
        user_id: int,
        raw_bytes: bytes,
        *,
        filename_hint: str = "",
        content_type: str = "",
        previous_filename: str | None = None,
    ) -> tuple[str, str]:
        """Save either a sanitized vector SVG icon ('upload_svg') or a 256x256 raster photo ('upload')."""
        if not raw_bytes:
            raise AvatarValidationError("empty", "Avatar file must not be empty.")
        if cls._looks_like_svg_upload(raw_bytes, filename_hint=filename_hint, content_type=content_type):
            saved = cls.save_uploaded_svg(
                user_id,
                raw_bytes,
                previous_filename=previous_filename,
            )
            return "upload_svg", saved
        saved = cls.save_uploaded_avatar(
            user_id,
            raw_bytes,
            previous_filename=previous_filename,
        )
        return "upload", saved

    @classmethod
    def save_uploaded_avatar(
        cls,
        user_id: int,
        raw_bytes: bytes,
        *,
        previous_filename: str | None = None,
    ) -> str:
        if not raw_bytes:
            raise AvatarValidationError("empty", "Avatar image must not be empty.")
        if len(raw_bytes) > MAX_AVATAR_BYTES:
            raise AvatarValidationError(
                "too_large",
                "Avatar image exceeds the maximum size of 2 MB.",
            )

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                src_format = (img.format or "").upper()
                if src_format not in ALLOWED_AVATAR_PIL_FORMATS:
                    raise AvatarValidationError(
                        "invalid_format",
                        "Unsupported image format. Allowed formats: PNG, JPEG, WebP, or SVG.",
                    )
                img.load()
                oriented = ImageOps.exif_transpose(img)
                w, h = oriented.size
                if w < 1 or h < 1:
                    raise AvatarValidationError("invalid_format", "Invalid image dimensions.")

                # Center-square crop, then high-quality Lanczos resize to 256x256 px
                side = min(w, h)
                left = max(0, (w - side) // 2)
                top = max(0, (h - side) // 2)
                square = oriented.crop((left, top, left + side, top + side))

                has_alpha = square.mode in ("RGBA", "LA") or (
                    square.mode == "P" and "transparency" in square.info
                )
                if src_format == "WEBP":
                    target_mode = "RGBA" if has_alpha else "RGB"
                    resized = square.convert(target_mode).resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="WEBP", quality=90, method=4)
                    ext = ".webp"
                elif has_alpha or src_format == "PNG":
                    target_mode = "RGBA" if has_alpha else "RGB"
                    resized = square.convert(target_mode).resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="PNG", optimize=True)
                    ext = ".png"
                else:
                    resized = square.convert("RGB").resize(
                        (AVATAR_EDGE_PX, AVATAR_EDGE_PX),
                        Image.Resampling.LANCZOS,
                    )
                    out_buf = io.BytesIO()
                    resized.save(out_buf, format="JPEG", quality=90, optimize=True)
                    ext = ".jpg"

                out_bytes = out_buf.getvalue()
        except AvatarValidationError:
            raise
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise AvatarValidationError(
                "invalid_format",
                "Unsupported or corrupted image file. Allowed formats: PNG, JPEG, WebP, or SVG.",
            ) from exc

        settings = get_settings()
        avatars_root = settings.avatars_dir.resolve()
        avatars_root.mkdir(parents=True, exist_ok=True)

        filename = f"u{int(user_id)}_{uuid.uuid4().hex[:12]}{ext}"
        dest = (avatars_root / filename).resolve()
        if dest.parent != avatars_root:
            raise AvatarValidationError("invalid_format", "Invalid destination avatar filename.")
        dest.write_bytes(out_bytes)

        if previous_filename and previous_filename != filename:
            cls.delete_avatar_file(previous_filename)

        return filename

    @classmethod
    def resolve_avatar_file(cls, filename: str | None) -> tuple[Path, str] | None:
        clean = (filename or "").strip()
        if not clean or "/" in clean or "\\" in clean or ".." in clean:
            return None
        ext = Path(clean).suffix.lower()
        media_type = _EXT_TO_MEDIA_TYPE.get(ext)
        if media_type is None:
            return None
        avatars_root = get_settings().avatars_dir.resolve()
        candidate = (avatars_root / clean).resolve()
        if candidate.parent != avatars_root or not candidate.is_file():
            return None
        return candidate, media_type

    @classmethod
    def delete_avatar_file(cls, filename: str | None) -> bool:
        clean = (filename or "").strip()
        if clean:
            _UPLOADED_SVG_RENDER_CACHE.pop(clean, None)
        resolved = cls.resolve_avatar_file(filename)
        if resolved is None:
            return False
        path, _ = resolved
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    @classmethod
    def extract_user_info(cls, user_or_ctx: Any) -> dict[str, Any]:
        """Normalize CurrentUserContext, User model, dict, or None for template rendering."""
        if user_or_ctx is None:
            return {
                "id": 0,
                "username": "guest",
                "display_name": "Guest",
                "bio": "",
                "avatar_type": "guest",
                "avatar_value": None,
                "avatar_color": None,
                "is_svg": False,
                "is_guest": True,
                "initials": "?",
                "tone": 0,
                "cache_v": "",
            }

        inner = getattr(user_or_ctx, "user", None)
        target = inner if inner is not None else user_or_ctx

        if isinstance(target, dict):
            uid = int(target.get("id") or target.get("user_id") or 0)
            username = str(target.get("username") or "").strip()
            display_name = str(target.get("display_name") or username or "").strip()
            bio = str(target.get("bio") or "").strip()
            avatar_type = str(target.get("avatar_type") or "initials").strip().lower()
            avatar_value = str(target.get("avatar_value") or "").strip() or None
            avatar_color = cls.normalize_stored_avatar_color(target.get("avatar_color"))
        else:
            uid = int(getattr(target, "id", 0) or 0)
            username = str(getattr(target, "username", "") or "").strip()
            display_name = str(getattr(target, "display_name", "") or username or "").strip()
            bio = str(getattr(target, "bio", "") or "").strip()
            avatar_type = str(getattr(target, "avatar_type", "initials") or "initials").strip().lower()
            raw_val = getattr(target, "avatar_value", None)
            avatar_value = str(raw_val).strip() if raw_val else None
            avatar_color = cls.normalize_stored_avatar_color(getattr(target, "avatar_color", None))

        is_guest = bool(uid <= 0 or not username or username.lower() == "guest")
        if is_guest:
            return {
                "id": 0,
                "username": "guest",
                "display_name": display_name or "Guest",
                "bio": "",
                "avatar_type": "guest",
                "avatar_value": None,
                "avatar_color": None,
                "is_svg": False,
                "is_guest": True,
                "initials": "?",
                "tone": 0,
                "cache_v": "",
            }

        if avatar_type == "svg":
            avatar_type = "upload_svg"

        if avatar_type == "upload" and avatar_value:
            resolved = cls.resolve_avatar_file(avatar_value)
            if resolved is None:
                avatar_type = "initials"
                avatar_value = None
            elif resolved[1] == "image/svg+xml":
                avatar_type = "upload_svg"
        elif avatar_type == "upload_svg" and avatar_value:
            resolved = cls.resolve_avatar_file(avatar_value)
            if resolved is None or resolved[1] != "image/svg+xml":
                avatar_type = "initials"
                avatar_value = None
        elif avatar_type == "preset":
            if cls.get_preset(avatar_value) is None:
                avatar_type = "initials"
                avatar_value = None
        else:
            avatar_type = "initials"
            avatar_value = None

        return {
            "id": uid,
            "username": username,
            "display_name": display_name or username,
            "bio": bio,
            "avatar_type": avatar_type,
            "avatar_value": avatar_value,
            "avatar_color": avatar_color,
            "is_svg": avatar_type in ("preset", "upload_svg"),
            "is_guest": False,
            "initials": cls.compute_initials(display_name, username),
            "tone": cls.compute_tone_index(username),
            "cache_v": Path(avatar_value).stem if avatar_value else "",
        }
