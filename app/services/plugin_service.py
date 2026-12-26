from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import lru_cache
import io
import json
import logging
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import Any
import zipfile

import yaml

from app.config import get_settings
from app.services.icon_service import resolve_icon_name

logger = logging.getLogger(__name__)


VALID_VIEW_MODES: tuple[str, ...] = ("list", "grid", "shelf")
VALID_COVER_ASPECTS: tuple[str, ...] = ("landscape", "portrait", "square")
VALID_SWATCH_SIZES: tuple[str, ...] = ("sm", "md", "lg")
DEFAULT_ITEM_ROW_ACTIONS: tuple[str, ...] = ("stock_adjust", "detail", "qr")
VALID_CAPTURE_MODES: tuple[str, ...] = ("photo", "text", "manual", "barcode")
DEFAULT_CAPTURE_MODES: tuple[str, ...] = ("photo", "text", "manual")
VALID_TRACKING_MODES: tuple[str, ...] = ("count", "fill_level", "capacity")
VALID_LOOKUP_TARGETS: tuple[str, ...] = ("form", "review")
VALID_PLUGIN_SETTING_TYPES: tuple[str, ...] = ("string", "secret", "boolean", "enum", "number")
BUILTIN_PLUGIN_DOMAINS: frozenset[str] = frozenset({"electronics", "fasteners", "filament", "literature"})
UNSAFE_PLUGIN_UPLOAD_EXTENSIONS: frozenset[str] = frozenset({".py", ".html", ".htm", ".js", ".mjs", ".cjs"})
_DOMAIN_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class PluginImportError(ValueError):
    """Raised when a plugin ZIP import, export, or deletion fails validation."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class PluginSettingDef:
    key: str
    setting_type: str = "string"
    default: Any = None
    options: tuple[str, ...] = field(default_factory=tuple)
    label: str = ""
    label_key: str | None = None
    description: str = ""
    description_key: str | None = None
    placeholder: str = ""


@dataclass(frozen=True)
class PluginAttributeDef:
    key: str
    attr_type: str = "string"
    label_key: str | None = None
    example: str = ""
    show_in_table: bool = False
    required: bool = False
    options: tuple[str, ...] = field(default_factory=tuple)
    unit: str = ""
    placeholder: str = ""
    max_rating: int = 5
    inline_edit: bool = False
    table_column: bool = False
    searchable: bool = True
    search_normalize: str | None = None


@dataclass(frozen=True)
class PluginCardConfig:
    subtitle: str | None = None
    badges: tuple[str, ...] = field(default_factory=tuple)
    cover_aspect: str = "landscape"


@dataclass(frozen=True)
class PluginTableConfig:
    swatch_attr: str | None = None
    swatch_size: str = "md"
    subline_attrs: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PluginViewsConfig:
    enabled: tuple[str, ...] = ("list",)
    default: str = "list"
    card: PluginCardConfig = field(default_factory=PluginCardConfig)
    table: PluginTableConfig = field(default_factory=PluginTableConfig)


@dataclass(frozen=True)
class PluginActionsConfig:
    item_row: tuple[str, ...] = DEFAULT_ITEM_ROW_ACTIONS


@dataclass(frozen=True)
class PluginListViewConfig:
    inline_actions: tuple[str, ...] = field(default_factory=tuple)


VALID_QUICK_FILTER_MATCH_MODES: tuple[str, ...] = ("token", "exact", "contains", "regex")


@dataclass(frozen=True)
class PluginHttpJsonLookupConfig:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 8.0
    result_path: str = ""
    mapping: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PluginLookupConfig:
    provider: str | None = None
    target: str = "form"
    input_label: str = ""
    input_label_key: str | None = None
    placeholder: str = ""
    placeholder_key: str | None = None
    auto_on_barcode: bool = False
    http_json: PluginHttpJsonLookupConfig | None = None


@dataclass(frozen=True)
class PluginCaptureConfig:
    modes: tuple[str, ...] = DEFAULT_CAPTURE_MODES
    default: str = "photo"
    barcode_target: str | None = None


@dataclass(frozen=True)
class PluginCapabilitiesConfig:
    lending: bool = False
    rating: bool = False
    rating_max: int = 5
    pick_by_light: bool = True


@dataclass(frozen=True)
class PluginTrackingConfig:
    mode: str = "count"
    capacity_attr: str | None = None
    remaining_attr: str | None = None
    consume_steps: tuple[float, ...] = field(default_factory=tuple)
    unit: str | None = None


@dataclass(frozen=True)
class PluginQuickFilterMatch:
    attribute: str | None = None
    value: str | None = None
    mode: str = "token"
    category_slug: str | None = None
    lending_status: str | None = None


@dataclass(frozen=True)
class PluginQuickFilterPill:
    key: str
    label: str = ""
    label_key: str | None = None
    match: PluginQuickFilterMatch | None = None


VALID_SEARCH_STATUS_MODES: tuple[str, ...] = (
    "low_stock",
    "borrowed",
    "attribute",
    "hidden",
)
VALID_SEARCH_SORT_OPTIONS: tuple[str, ...] = (
    "updated_desc",
    "name_asc",
    "name_desc",
    "quantity_asc",
    "quantity_desc",
    "rating_desc",
    "rating_asc",
)
DEFAULT_SEARCH_SORT_OPTIONS: tuple[str, ...] = (
    "updated_desc",
    "name_asc",
    "quantity_asc",
    "quantity_desc",
)
VALID_ATTRIBUTE_NORMALIZERS: tuple[str, ...] = (
    "strip_hyphens",
    "compact_whitespace",
)


@dataclass(frozen=True)
class PluginSearchStatusFilterConfig:
    mode: str = "low_stock"
    label: str = ""
    label_key: str | None = None
    attribute: str | None = None
    value: str | None = None


@dataclass(frozen=True)
class PluginSearchConfig:
    placeholder: str = ""
    placeholder_key: str | None = None
    label: str = ""
    label_key: str | None = None
    status_filter: PluginSearchStatusFilterConfig = field(
        default_factory=PluginSearchStatusFilterConfig
    )
    rating_filter: bool | None = None
    default_sort: str = "updated_desc"
    sort_options: tuple[str, ...] = field(default_factory=tuple)
    show_location: bool = True
    show_category: bool = True


@dataclass(frozen=True)
class PluginQuickFiltersConfig:
    all_label: str = ""
    all_label_key: str | None = None
    label: str = ""
    label_key: str | None = None
    dynamic_attribute: str | None = None
    pills: tuple[PluginQuickFilterPill, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PluginManifest:
    name: str
    version: str
    display_name: str
    display_name_key: str | None
    description: str
    description_key: str | None
    icon: str
    default_unit: str
    plugin_dir: Path
    attributes: tuple[PluginAttributeDef, ...] = field(default_factory=tuple)
    tools: tuple[str, ...] = field(default_factory=tuple)
    prompt_file: str = "prompt.txt"
    categories_file: str = "categories.yaml"
    views: PluginViewsConfig = field(default_factory=PluginViewsConfig)
    actions: PluginActionsConfig = field(default_factory=PluginActionsConfig)
    list_view: PluginListViewConfig = field(default_factory=PluginListViewConfig)
    capture: PluginCaptureConfig = field(default_factory=PluginCaptureConfig)
    lookup: PluginLookupConfig = field(default_factory=PluginLookupConfig)
    capabilities: PluginCapabilitiesConfig = field(default_factory=PluginCapabilitiesConfig)
    tracking: PluginTrackingConfig = field(default_factory=PluginTrackingConfig)
    quick_filters: PluginQuickFiltersConfig = field(default_factory=PluginQuickFiltersConfig)
    search: PluginSearchConfig = field(default_factory=PluginSearchConfig)
    settings: tuple[PluginSettingDef, ...] = field(default_factory=tuple)
    is_custom: bool = False

    @property
    def prompt_path(self) -> Path:
        return self.plugin_dir / self.prompt_file

    @property
    def categories_path(self) -> Path:
        return self.plugin_dir / self.categories_file

    @property
    def locales_dir(self) -> Path:
        return self.plugin_dir / "locales"

    @property
    def tools_dir(self) -> Path:
        return self.plugin_dir / "tools"

    @property
    def badges_dir(self) -> Path:
        return self.plugin_dir / "badges"

    @property
    def templates_dir(self) -> Path:
        return self.plugin_dir / "templates"


class PluginLoaderService:
    """Discovers declarative domain plugins under plugins/<domain>/ and data/custom_plugins/<domain>/."""

    def __init__(
        self,
        plugins_dir: Path | None = None,
        custom_plugins_dir: Path | None = None,
    ) -> None:
        self._explicit_plugins_dir = plugins_dir
        self._explicit_custom_plugins_dir = custom_plugins_dir
        self._plugins: dict[str, PluginManifest] = {}
        self.reload_plugins()

    @property
    def plugins_dir(self) -> Path:
        if self._explicit_plugins_dir is not None:
            return self._explicit_plugins_dir
        return get_settings().plugins_dir

    @property
    def custom_plugins_dir(self) -> Path:
        if self._explicit_custom_plugins_dir is not None:
            return self._explicit_custom_plugins_dir
        return get_settings().custom_plugins_dir

    @staticmethod
    def _parse_manifest_dir(sub: Path, *, is_custom: bool) -> PluginManifest | None:
        manifest_path = sub / "manifest.yaml"
        if not manifest_path.exists():
            return None
        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                return None
            domain = str(raw.get("name") or sub.name).strip().lower()
            if not domain:
                return None

            attrs_raw = raw.get("attributes") or []
            attrs: list[PluginAttributeDef] = []
            if isinstance(attrs_raw, list):
                for entry in attrs_raw:
                    if not isinstance(entry, dict) or not entry.get("key"):
                        continue
                    key = str(entry["key"]).strip()
                    options_raw = entry.get("options") or []
                    options_tuple = (
                        tuple(str(o).strip() for o in options_raw if str(o).strip())
                        if isinstance(options_raw, list)
                        else ()
                    )
                    try:
                        raw_max = int(entry.get("max", 5) or 5)
                    except (TypeError, ValueError):
                        raw_max = 5
                    max_rating = max(1, min(10, raw_max))
                    raw_norm = str(entry.get("search_normalize") or "").strip().lower()
                    search_normalize = (
                        raw_norm if raw_norm in VALID_ATTRIBUTE_NORMALIZERS else None
                    )
                    attrs.append(
                        PluginAttributeDef(
                            key=key,
                            attr_type=str(entry.get("type") or "string").strip().lower(),
                            label_key=str(entry["label_key"]).strip()
                            if entry.get("label_key")
                            else f"plugins.{domain}.attributes.{key}",
                            example=str(entry.get("example") or ""),
                            show_in_table=bool(entry.get("show_in_table", False)),
                            required=bool(entry.get("required", False)),
                            options=options_tuple,
                            unit=str(entry.get("unit") or "").strip(),
                            placeholder=str(entry.get("placeholder") or "").strip(),
                            max_rating=max_rating,
                            inline_edit=bool(entry.get("inline_edit", False)),
                            table_column=bool(entry.get("table_column", False)),
                            searchable=bool(entry.get("searchable", True)),
                            search_normalize=search_normalize,
                        )
                    )

            tools_raw = raw.get("tools") or []
            tools_tuple = (
                tuple(str(t).strip() for t in tools_raw if str(t).strip())
                if isinstance(tools_raw, list)
                else ()
            )

            # Parse optional views configuration
            views_raw = raw.get("views") if isinstance(raw.get("views"), dict) else {}
            enabled_raw = views_raw.get("enabled")
            enabled_list: list[str] = []
            if isinstance(enabled_raw, list):
                for mode in enabled_raw:
                    m = str(mode).strip().lower()
                    if m in VALID_VIEW_MODES and m not in enabled_list:
                        enabled_list.append(m)
            if not enabled_list:
                enabled_list = ["list"]
            default_view = str(views_raw.get("default") or enabled_list[0]).strip().lower()
            if default_view not in enabled_list:
                default_view = enabled_list[0]

            card_raw = views_raw.get("card") if isinstance(views_raw.get("card"), dict) else {}
            subtitle_raw = card_raw.get("subtitle")
            subtitle = str(subtitle_raw).strip() if subtitle_raw else None
            badges_raw = card_raw.get("badges") or []
            badges_tuple = (
                tuple(str(b).strip() for b in badges_raw if str(b).strip())
                if isinstance(badges_raw, list)
                else ()
            )
            cover_aspect = str(card_raw.get("cover_aspect") or "landscape").strip().lower()
            if cover_aspect not in VALID_COVER_ASPECTS:
                cover_aspect = "landscape"

            table_raw = views_raw.get("table") if isinstance(views_raw.get("table"), dict) else {}
            swatch_raw = table_raw.get("swatch_attr")
            swatch_attr = str(swatch_raw).strip() if swatch_raw else None
            swatch_size = str(table_raw.get("swatch_size") or "md").strip().lower()
            if swatch_size not in VALID_SWATCH_SIZES:
                swatch_size = "md"
            subline_raw = table_raw.get("subline_attrs") or []
            subline_tuple = (
                tuple(str(s).strip() for s in subline_raw if str(s).strip())
                if isinstance(subline_raw, list)
                else ()
            )

            views_cfg = PluginViewsConfig(
                enabled=tuple(enabled_list),
                default=default_view,
                card=PluginCardConfig(
                    subtitle=subtitle,
                    badges=badges_tuple,
                    cover_aspect=cover_aspect,
                ),
                table=PluginTableConfig(
                    swatch_attr=swatch_attr,
                    swatch_size=swatch_size,
                    subline_attrs=subline_tuple,
                ),
            )

            # Parse optional actions configuration
            actions_raw = raw.get("actions") if isinstance(raw.get("actions"), dict) else {}
            if "item_row" in actions_raw and isinstance(actions_raw["item_row"], list):
                item_row_tuple = tuple(
                    str(a).strip() for a in actions_raw["item_row"] if str(a).strip()
                )
            else:
                item_row_tuple = DEFAULT_ITEM_ROW_ACTIONS
            actions_cfg = PluginActionsConfig(item_row=item_row_tuple)

            # Parse optional list_view configuration
            list_view_raw = raw.get("list_view") if isinstance(raw.get("list_view"), dict) else {}
            inline_raw = list_view_raw.get("inline_actions")
            inline_actions_tuple = (
                tuple(str(a).strip().lower() for a in inline_raw if str(a).strip())
                if isinstance(inline_raw, list)
                else ()
            )
            list_view_cfg = PluginListViewConfig(inline_actions=inline_actions_tuple)

            # Parse optional capture configuration
            capture_raw = raw.get("capture") if isinstance(raw.get("capture"), dict) else {}
            cap_modes_raw = capture_raw.get("modes")
            cap_modes_list: list[str] = []
            if isinstance(cap_modes_raw, list):
                for mode in cap_modes_raw:
                    m = str(mode).strip().lower()
                    if m in VALID_CAPTURE_MODES and m not in cap_modes_list:
                        cap_modes_list.append(m)
            if not cap_modes_list:
                cap_modes_list = list(DEFAULT_CAPTURE_MODES)
            cap_default = str(capture_raw.get("default") or cap_modes_list[0]).strip().lower()
            if cap_default not in cap_modes_list:
                cap_default = cap_modes_list[0]
            barcode_target_raw = capture_raw.get("barcode_target")
            barcode_target = str(barcode_target_raw).strip() if barcode_target_raw else None
            capture_cfg = PluginCaptureConfig(
                modes=tuple(cap_modes_list),
                default=cap_default,
                barcode_target=barcode_target,
            )

            # Parse optional lookup configuration (top-level `lookup:` or `capture.lookup`)
            lookup_raw_obj = raw.get("lookup")
            if lookup_raw_obj is None:
                lookup_raw_obj = capture_raw.get("lookup")
            if isinstance(lookup_raw_obj, str):
                lookup_provider_name = lookup_raw_obj.strip().lower() or None
                lookup_cfg = PluginLookupConfig(provider=lookup_provider_name)
            elif isinstance(lookup_raw_obj, dict):
                l_prov_raw = lookup_raw_obj.get("provider")
                l_prov = str(l_prov_raw).strip().lower() if l_prov_raw else None
                http_cfg: PluginHttpJsonLookupConfig | None = None
                http_raw = lookup_raw_obj.get("http_json")
                if isinstance(http_raw, dict) and str(http_raw.get("url") or "").strip():
                    raw_headers = http_raw.get("headers") if isinstance(http_raw.get("headers"), dict) else {}
                    headers_dict = {
                        str(k).strip(): str(v)
                        for k, v in raw_headers.items()
                        if str(k).strip()
                    }
                    try:
                        timeout_s = max(1.0, min(30.0, float(http_raw.get("timeout_s", 8.0) or 8.0)))
                    except (TypeError, ValueError):
                        timeout_s = 8.0
                    raw_mapping = http_raw.get("mapping") if isinstance(http_raw.get("mapping"), dict) else {}
                    http_cfg = PluginHttpJsonLookupConfig(
                        url=str(http_raw.get("url") or "").strip(),
                        headers=headers_dict,
                        timeout_s=timeout_s,
                        result_path=str(http_raw.get("result_path") or "").strip(),
                        mapping=dict(raw_mapping),
                    )
                    if not l_prov:
                        l_prov = f"{domain}_http"
                l_target = str(lookup_raw_obj.get("target") or "form").strip().lower()
                if l_target not in VALID_LOOKUP_TARGETS:
                    l_target = "form"
                lookup_cfg = PluginLookupConfig(
                    provider=l_prov,
                    target=l_target,
                    input_label=str(lookup_raw_obj.get("input_label") or "").strip(),
                    input_label_key=(
                        str(lookup_raw_obj["input_label_key"]).strip()
                        if lookup_raw_obj.get("input_label_key")
                        else None
                    ),
                    placeholder=str(lookup_raw_obj.get("placeholder") or "").strip(),
                    placeholder_key=(
                        str(lookup_raw_obj["placeholder_key"]).strip()
                        if lookup_raw_obj.get("placeholder_key")
                        else None
                    ),
                    auto_on_barcode=bool(lookup_raw_obj.get("auto_on_barcode", False)),
                    http_json=http_cfg,
                )
            else:
                lookup_cfg = PluginLookupConfig()

            # Parse optional capabilities configuration
            caps_raw = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
            rating_raw = caps_raw.get("rating")
            if isinstance(rating_raw, dict):
                rating_enabled = bool(rating_raw.get("enabled", True))
                try:
                    raw_rmax = int(rating_raw.get("max", 5) or 5)
                except (TypeError, ValueError):
                    raw_rmax = 5
            else:
                rating_enabled = bool(rating_raw)
                try:
                    raw_rmax = int(caps_raw.get("rating_max", 5) or 5)
                except (TypeError, ValueError):
                    raw_rmax = 5
            rating_max = max(1, min(10, raw_rmax))
            caps_cfg = PluginCapabilitiesConfig(
                lending=bool(caps_raw.get("lending", False)),
                rating=rating_enabled,
                rating_max=rating_max,
                pick_by_light=bool(caps_raw.get("pick_by_light", True)),
            )

            # Parse optional tracking configuration
            tracking_raw = raw.get("tracking") if isinstance(raw.get("tracking"), dict) else {}
            t_mode = str(tracking_raw.get("mode") or "count").strip().lower()
            if t_mode not in VALID_TRACKING_MODES:
                t_mode = "count"
            cap_attr_raw = tracking_raw.get("capacity_attr")
            cap_attr = str(cap_attr_raw).strip() if cap_attr_raw else None
            rem_attr_raw = tracking_raw.get("remaining_attr")
            rem_attr = str(rem_attr_raw).strip() if rem_attr_raw else None
            steps_raw = tracking_raw.get("consume_steps") or []
            steps_list: list[float] = []
            if isinstance(steps_raw, list):
                for s in steps_raw:
                    try:
                        val = float(s)
                        if val > 0:
                            steps_list.append(val)
                    except (TypeError, ValueError):
                        continue
            t_unit_raw = tracking_raw.get("unit")
            t_unit = str(t_unit_raw).strip() if t_unit_raw else None
            tracking_cfg = PluginTrackingConfig(
                mode=t_mode,
                capacity_attr=cap_attr,
                remaining_attr=rem_attr,
                consume_steps=tuple(steps_list),
                unit=t_unit,
            )

            # Parse optional quick_filters configuration
            qf_raw = (
                raw.get("quick_filters")
                if isinstance(raw.get("quick_filters"), dict)
                else {}
            )
            qf_pills: list[PluginQuickFilterPill] = []
            seen_pill_keys: set[str] = set()
            for entry in qf_raw.get("pills") or []:
                if not isinstance(entry, dict):
                    continue
                p_key = str(entry.get("key") or "").strip().lower()
                if not p_key or p_key in seen_pill_keys:
                    continue
                seen_pill_keys.add(p_key)
                match_raw = entry.get("match")
                match_cfg: PluginQuickFilterMatch | None = None
                if isinstance(match_raw, dict):
                    m_attr = (
                        str(match_raw["attribute"]).strip()
                        if match_raw.get("attribute")
                        else None
                    )
                    m_val = (
                        str(match_raw["value"]).strip()
                        if match_raw.get("value") is not None
                        else None
                    )
                    m_mode = str(match_raw.get("mode") or "token").strip().lower()
                    if m_mode not in VALID_QUICK_FILTER_MATCH_MODES:
                        m_mode = "token"
                    m_cat = (
                        str(match_raw["category_slug"]).strip().lower()
                        if match_raw.get("category_slug")
                        else None
                    )
                    m_lend = (
                        str(match_raw["lending_status"]).strip().lower()
                        if match_raw.get("lending_status")
                        else None
                    )
                    if m_lend not in ("on_shelf", "lent_out"):
                        m_lend = None
                    if m_attr or m_cat or m_lend:
                        match_cfg = PluginQuickFilterMatch(
                            attribute=m_attr,
                            value=m_val,
                            mode=m_mode,
                            category_slug=m_cat,
                            lending_status=m_lend,
                        )
                qf_pills.append(
                    PluginQuickFilterPill(
                        key=p_key,
                        label=str(entry.get("label") or "").strip(),
                        label_key=(
                            str(entry["label_key"]).strip()
                            if entry.get("label_key")
                            else None
                        ),
                        match=match_cfg,
                    )
                )
            dyn_attr_raw = qf_raw.get("dynamic_attribute")
            quick_filters_cfg = PluginQuickFiltersConfig(
                all_label=str(qf_raw.get("all_label") or "").strip(),
                all_label_key=(
                    str(qf_raw["all_label_key"]).strip()
                    if qf_raw.get("all_label_key")
                    else None
                ),
                label=str(qf_raw.get("label") or "").strip(),
                label_key=(
                    str(qf_raw["label_key"]).strip()
                    if qf_raw.get("label_key")
                    else None
                ),
                dynamic_attribute=str(dyn_attr_raw).strip() if dyn_attr_raw else None,
                pills=tuple(qf_pills),
            )

            # Parse optional search configuration
            search_raw = raw.get("search") if isinstance(raw.get("search"), dict) else {}
            sf_raw = search_raw.get("status_filter")
            if isinstance(sf_raw, str):
                sf_mode = sf_raw.strip().lower()
                if sf_mode not in VALID_SEARCH_STATUS_MODES:
                    sf_mode = "low_stock"
                status_filter_cfg = PluginSearchStatusFilterConfig(mode=sf_mode)
            elif isinstance(sf_raw, dict):
                sf_mode = str(sf_raw.get("mode") or "low_stock").strip().lower()
                if sf_mode not in VALID_SEARCH_STATUS_MODES:
                    sf_mode = "low_stock"
                sf_attr = (
                    str(sf_raw["attribute"]).strip()
                    if sf_raw.get("attribute")
                    else None
                )
                sf_val = (
                    str(sf_raw["value"]).strip()
                    if sf_raw.get("value") is not None and str(sf_raw.get("value")).strip()
                    else None
                )
                status_filter_cfg = PluginSearchStatusFilterConfig(
                    mode=sf_mode,
                    label=str(sf_raw.get("label") or "").strip(),
                    label_key=(
                        str(sf_raw["label_key"]).strip()
                        if sf_raw.get("label_key")
                        else None
                    ),
                    attribute=sf_attr,
                    value=sf_val,
                )
            else:
                status_filter_cfg = PluginSearchStatusFilterConfig()

            rf_raw = search_raw.get("rating_filter")
            rating_filter_cfg: bool | None = (
                bool(rf_raw) if isinstance(rf_raw, bool) else None
            )

            sort_opts_raw = search_raw.get("sort_options")
            sort_opts_list: list[str] = []
            if isinstance(sort_opts_raw, list):
                for s_opt in sort_opts_raw:
                    s_key = str(s_opt).strip().lower()
                    if s_key in VALID_SEARCH_SORT_OPTIONS and s_key not in sort_opts_list:
                        sort_opts_list.append(s_key)

            def_sort_raw = str(search_raw.get("default_sort") or "updated_desc").strip().lower()
            if def_sort_raw not in VALID_SEARCH_SORT_OPTIONS:
                def_sort_raw = "updated_desc"

            facets_raw = (
                search_raw.get("facets")
                if isinstance(search_raw.get("facets"), dict)
                else {}
            )
            show_loc = bool(
                facets_raw.get("location", search_raw.get("show_location", True))
            )
            show_cat = bool(
                facets_raw.get("category", search_raw.get("show_category", True))
            )

            search_cfg = PluginSearchConfig(
                placeholder=str(search_raw.get("placeholder") or "").strip(),
                placeholder_key=(
                    str(search_raw["placeholder_key"]).strip()
                    if search_raw.get("placeholder_key")
                    else None
                ),
                label=str(search_raw.get("label") or "").strip(),
                label_key=(
                    str(search_raw["label_key"]).strip()
                    if search_raw.get("label_key")
                    else None
                ),
                status_filter=status_filter_cfg,
                rating_filter=rating_filter_cfg,
                default_sort=def_sort_raw,
                sort_options=tuple(sort_opts_list),
                show_location=show_loc,
                show_category=show_cat,
            )

            settings_defs: list[PluginSettingDef] = []
            seen_setting_keys: set[str] = set()
            for s_entry in raw.get("settings") or []:
                if not isinstance(s_entry, dict):
                    continue
                s_key = str(s_entry.get("key") or "").strip()
                if not s_key or s_key in seen_setting_keys:
                    continue
                seen_setting_keys.add(s_key)
                s_type = str(s_entry.get("type") or "string").strip().lower()
                if s_type not in VALID_PLUGIN_SETTING_TYPES:
                    s_type = "string"
                s_opts = tuple(
                    str(opt).strip()
                    for opt in (s_entry.get("options") or [])
                    if str(opt).strip()
                )
                s_default = s_entry.get("default")
                if s_type == "boolean":
                    if s_default is None:
                        s_default = False
                    elif not isinstance(s_default, bool):
                        s_default = str(s_default).strip().lower() in ("1", "true", "yes", "on")
                elif s_type == "number":
                    if s_default is not None and s_default != "":
                        try:
                            num_f = float(s_default)
                            s_default = int(num_f) if num_f.is_integer() else num_f
                        except (TypeError, ValueError):
                            s_default = None
                elif s_default is not None:
                    s_default = str(s_default)

                settings_defs.append(
                    PluginSettingDef(
                        key=s_key,
                        setting_type=s_type,
                        default=s_default,
                        options=s_opts,
                        label=str(s_entry.get("label") or "").strip(),
                        label_key=(
                            str(s_entry["label_key"]).strip()
                            if s_entry.get("label_key")
                            else None
                        ),
                        description=str(s_entry.get("description") or "").strip(),
                        description_key=(
                            str(s_entry["description_key"]).strip()
                            if s_entry.get("description_key")
                            else None
                        ),
                        placeholder=str(s_entry.get("placeholder") or "").strip(),
                    )
                )

            return PluginManifest(
                name=domain,
                version=str(raw.get("version") or "0.1.0"),
                display_name=str(raw.get("display_name") or domain.title()),
                display_name_key=(
                    str(raw["display_name_key"]).strip()
                    if raw.get("display_name_key")
                    else f"plugins.{domain}.display_name"
                ),
                description=str(raw.get("description") or ""),
                description_key=(
                    str(raw["description_key"]).strip()
                    if raw.get("description_key")
                    else f"plugins.{domain}.description"
                ),
                icon=resolve_icon_name(str(raw.get("icon") or domain)),
                default_unit=str(raw.get("default_unit") or "pcs"),
                plugin_dir=sub,
                attributes=tuple(attrs),
                tools=tools_tuple,
                prompt_file=str(raw.get("prompt_file") or "prompt.txt"),
                categories_file=str(raw.get("categories_file") or "categories.yaml"),
                views=views_cfg,
                actions=actions_cfg,
                list_view=list_view_cfg,
                capture=capture_cfg,
                lookup=lookup_cfg,
                capabilities=caps_cfg,
                tracking=tracking_cfg,
                quick_filters=quick_filters_cfg,
                search=search_cfg,
                settings=tuple(settings_defs),
                is_custom=is_custom,
            )
        except Exception as exc:
            logger.warning("Failed to load plugin manifest %s: %s", manifest_path, exc)
            return None

    def reload_plugins(self) -> list[PluginManifest]:
        self._plugins.clear()

        for root, is_custom in (
            (self.plugins_dir, False),
            (self.custom_plugins_dir, True),
        ):
            if not root.exists():
                continue
            for sub in sorted(root.iterdir()):
                if not sub.is_dir() or sub.name.startswith((".", "_")):
                    continue
                manifest = self._parse_manifest_dir(sub, is_custom=is_custom)
                if manifest is not None:
                    self._plugins[manifest.name] = manifest

        try:
            from app.services.lookup_service import get_lookup_registry

            get_lookup_registry().sync_plugin_providers(self._plugins.values())
        except Exception as exc:
            logger.warning("Failed to sync plugin lookup providers: %s", exc)

        try:
            from app.routers.views import refresh_plugin_template_loader

            refresh_plugin_template_loader(self.list_plugins())
        except Exception as exc:
            logger.debug("Skipped refreshing view template loader: %s", exc)

        return self.list_plugins()

    def list_plugins(self) -> list[PluginManifest]:
        return list(self._plugins.values())

    def get_plugin(self, domain: str) -> PluginManifest | None:
        return self._plugins.get((domain or "").strip().lower())

    def has_lending(self, domain: str) -> bool:
        plugin = self.get_plugin(domain)
        return bool(plugin and plugin.capabilities.lending)

    def has_rating(self, domain: str) -> bool:
        plugin = self.get_plugin(domain)
        if plugin is None:
            return False
        return bool(plugin.capabilities.rating) or ("rating" in plugin.actions.item_row)

    def get_rating_max(self, domain: str) -> int:
        plugin = self.get_plugin(domain)
        if plugin is None:
            return 5
        return int(plugin.capabilities.rating_max)

    def has_pick_by_light(self, domain: str) -> bool:
        plugin = self.get_plugin(domain)
        if plugin is None:
            return True
        return bool(plugin.capabilities.pick_by_light)

    def has_table_actions(
        self,
        domain: str,
        *,
        can_adjust: bool = True,
        can_lend: bool = True,
    ) -> bool:
        """Return True if the inventory table's Actions column can render at least one control."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return True
        if plugin.tracking.mode in ("fill_level", "capacity"):
            return True
        if plugin.capabilities.lending and can_lend:
            return True
        if plugin.capabilities.rating or ("rating" in plugin.actions.item_row):
            return True
        if "stock_adjust" in plugin.actions.item_row and can_adjust:
            return True
        if plugin.capabilities.pick_by_light:
            return True
        return False

    @staticmethod
    def _translate_with_fallback(
        t: Any,
        key: str | None,
        fallback: str = "",
    ) -> str:
        if key and callable(t):
            translated = t(key)
            if translated and translated != key:
                return str(translated)
        return fallback

    def get_quick_filter_pills(
        self,
        domain: str,
        t: Any = None,
        extra_values: Sequence[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Return ``(key, label)`` quick-filter pills declared for a domain."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return []
        qf = plugin.quick_filters
        cleaned_extra: list[str] = []
        seen_keys = {p.key for p in qf.pills}
        for raw_val in extra_values or ():
            val = str(raw_val or "").strip()
            v_low = val.lower()
            if val and v_low not in seen_keys:
                seen_keys.add(v_low)
                cleaned_extra.append(val)

        if not qf.pills and not cleaned_extra:
            return []

        all_lbl = self._translate_with_fallback(
            t,
            qf.all_label_key,
            qf.all_label,
        )
        if not all_lbl:
            all_lbl = self._translate_with_fallback(t, "locations.filter_all", "All")

        result: list[tuple[str, str]] = [("", all_lbl)]
        for pill in qf.pills:
            p_lbl = self._translate_with_fallback(
                t,
                pill.label_key,
                pill.label or pill.key.replace("_", " ").title(),
            )
            result.append((pill.key, p_lbl))
        for val in cleaned_extra:
            result.append((val.lower(), val))
        return result

    def get_quick_filters_label(
        self,
        domain: str,
        t: Any = None,
    ) -> str:
        """Return the accessible group label for a domain's quick-filter pills."""
        plugin = self.get_plugin(domain)
        clean_dom = (domain or "").strip().lower()
        if plugin is not None:
            qf = plugin.quick_filters
            lbl = self._translate_with_fallback(t, qf.label_key, qf.label)
            if lbl:
                return lbl
        fallback_lbl = self._translate_with_fallback(
            t,
            f"inventory_filters.pills_label_{clean_dom}",
            "",
        )
        if fallback_lbl:
            return fallback_lbl
        return self._translate_with_fallback(t, "nav.inventory", "Quick filters")

    def get_quick_filter_pill_match(
        self,
        domain: str,
        class_token: str,
    ) -> PluginQuickFilterMatch | None:
        """Return the declarative match rule for a pill key, if configured."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return None
        tok = (class_token or "").strip().lower()
        if not tok:
            return None
        for pill in plugin.quick_filters.pills:
            if pill.key == tok:
                return pill.match
        return None

    def get_search_placeholder(self, domain: str, t: Any = None) -> str:
        """Resolve the inventory search input placeholder for a domain."""
        plugin = self.get_plugin(domain)
        clean_dom = (domain or "").strip().lower()
        if plugin is not None:
            sc = plugin.search
            val = self._translate_with_fallback(t, sc.placeholder_key, sc.placeholder)
            if val:
                return val
        fallback = self._translate_with_fallback(
            t,
            f"inventory_filters.search_placeholder_{clean_dom}",
            "",
        )
        if fallback:
            return fallback
        return self._translate_with_fallback(
            t,
            "dashboard.search_placeholder",
            "Search...",
        )

    def get_search_label(self, domain: str, t: Any = None) -> str:
        """Resolve the inventory search input label for a domain."""
        plugin = self.get_plugin(domain)
        clean_dom = (domain or "").strip().lower()
        if plugin is not None:
            sc = plugin.search
            val = self._translate_with_fallback(t, sc.label_key, sc.label)
            if val:
                return val
        fallback = self._translate_with_fallback(
            t,
            f"inventory_filters.search_label_{clean_dom}",
            "",
        )
        if fallback:
            return fallback
        return self._translate_with_fallback(
            t,
            "inventory_filters.search_label_electronics",
            "Search",
        )

    def get_status_filter_config(self, domain: str, t: Any = None) -> dict[str, Any]:
        """Return resolved status toggle configuration (low_stock / borrowed / attribute / hidden)."""
        plugin = self.get_plugin(domain)
        sf = plugin.search.status_filter if plugin is not None else PluginSearchStatusFilterConfig()
        mode = sf.mode
        if mode == "hidden":
            return {
                "visible": False,
                "mode": "hidden",
                "label": "",
                "attribute": None,
                "value": None,
            }
        default_key = (
            "inventory_filters.borrowed_only_label"
            if mode == "borrowed"
            else "inventory.low_only_label"
        )
        default_text = "Borrowed only" if mode == "borrowed" else "Low stock only"
        lbl = self._translate_with_fallback(t, sf.label_key, sf.label)
        if not lbl:
            lbl = self._translate_with_fallback(t, default_key, default_text)
        return {
            "visible": True,
            "mode": mode,
            "label": lbl,
            "attribute": sf.attribute,
            "value": sf.value,
        }

    def is_rating_filter_enabled(self, domain: str) -> bool:
        """Return True when the rating filter should be offered for this domain."""
        if not self.has_rating(domain):
            return False
        plugin = self.get_plugin(domain)
        if plugin is not None and plugin.search.rating_filter is False:
            return False
        return True

    def get_sort_options(self, domain: str) -> tuple[str, ...]:
        """Return allowed sort keys for this domain, gating rating sorts on capabilities.rating."""
        plugin = self.get_plugin(domain)
        rating_ok = self.has_rating(domain)
        configured = plugin.search.sort_options if plugin is not None else ()
        if configured:
            filtered = tuple(
                opt
                for opt in configured
                if rating_ok or not opt.startswith("rating_")
            )
            if filtered:
                return filtered
        opts = list(DEFAULT_SEARCH_SORT_OPTIONS)
        if rating_ok:
            opts.extend(["rating_desc", "rating_asc"])
        return tuple(opts)

    def get_default_sort(self, domain: str) -> str:
        """Return the default sort key for this domain."""
        plugin = self.get_plugin(domain)
        allowed = self.get_sort_options(domain)
        if plugin is not None and plugin.search.default_sort in allowed:
            return plugin.search.default_sort
        return allowed[0] if allowed else "updated_desc"

    def get_search_facets_config(self, domain: str) -> dict[str, bool]:
        """Return visibility flags for location and category facet dropdowns."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return {"location": True, "category": True}
        return {
            "location": plugin.search.show_location,
            "category": plugin.search.show_category,
        }

    def get_non_searchable_attribute_keys(self, domain: str) -> set[str]:
        """Return attribute keys explicitly marked searchable: false in manifest.yaml."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return set()
        return {attr.key for attr in plugin.attributes if not attr.searchable}

    def get_attribute_search_normalizers(self, domain: str) -> dict[str, str]:
        """Return mapping of attribute key -> search_normalize mode from manifest.yaml."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return {}
        return {
            attr.key: attr.search_normalize
            for attr in plugin.attributes
            if attr.search_normalize
        }

    def get_attribute_label(
        self,
        attr: PluginAttributeDef,
        t: Any = None,
    ) -> str:
        translator = t if callable(t) else (lambda k, **_kw: k)
        lbl = translator(attr.label_key) if attr.label_key else attr.key
        if not lbl or lbl == attr.label_key:
            lbl = attr.key.replace("_", " ").title()
        return lbl

    def get_form_fields(
        self,
        domain: str,
        t: Any = None,
    ) -> list[dict[str, Any]]:
        """Return all manifest attributes formatted for generic form rendering."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return []
        fields: list[dict[str, Any]] = []
        for attr in plugin.attributes:
            fields.append(
                {
                    "key": attr.key,
                    "label": self.get_attribute_label(attr, t=t),
                    "type": attr.attr_type,
                    "required": attr.required,
                    "options": list(attr.options),
                    "unit": attr.unit,
                    "placeholder": attr.placeholder or attr.example,
                    "max": attr.max_rating,
                }
            )
        return fields

    def get_table_columns(
        self,
        domain: str,
        t: Any = None,
    ) -> list[dict[str, Any]]:
        """Return manifest-driven attributes flagged show_in_table=True for dynamic inventory rendering."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return []
        cols: list[dict[str, Any]] = []
        for attr in plugin.attributes:
            if not attr.show_in_table:
                continue
            lbl = self.get_attribute_label(attr, t=t)
            cols.append(
                {
                    "key": attr.key,
                    "label": lbl,
                    "type": attr.attr_type,
                    "unit": attr.unit,
                    "max": attr.max_rating,
                    "inline_edit": attr.inline_edit,
                    "table_column": attr.table_column,
                    "options": list(attr.options),
                    "is_footprint": attr.attr_type == "footprint"
                    or attr.key in ("package", "footprint"),
                }
            )
        return cols

    def resolve_badge_file(self, domain: str, badge_name: str) -> Path | None:
        """Resolve a safe plugin-local SVG badge file under plugins/<domain>/badges/."""
        plugin = self.get_plugin(domain)
        if plugin is None or not badge_name:
            return None
        raw = str(badge_name).strip()
        if raw.lower().endswith(".svg"):
            raw = raw[:-4]
        if not raw or "/" in raw or "\\" in raw or ".." in raw:
            return None
        safe_slug = "".join(ch for ch in raw if ch.isalnum() or ch in ("-", "_", "."))
        if not safe_slug or safe_slug != raw:
            return None
        badges_root = plugin.badges_dir.resolve()
        if not badges_root.is_dir():
            return None
        for candidate_name in (f"{safe_slug}.svg", f"{safe_slug.lower()}.svg"):
            candidate = (badges_root / candidate_name).resolve()
            if candidate.is_relative_to(badges_root) and candidate.is_file():
                return candidate
        return None

    def get_badge_url(self, domain: str, badge_name: str) -> str | None:
        """Return the API URL for a plugin-local SVG badge if it exists."""
        resolved = self.resolve_badge_file(domain, badge_name)
        if resolved is None:
            return None
        return f"/api/plugins/{domain}/badges/{resolved.stem}"

    def load_prompt_template(self, domain: str = "electronics") -> str | None:
        plugin = self.get_plugin(domain)
        if plugin and plugin.prompt_path.exists():
            return plugin.prompt_path.read_text(encoding="utf-8")
        fallback = self.plugins_dir / (domain or "electronics") / "prompt.txt"
        if fallback.exists():
            return fallback.read_text(encoding="utf-8")
        return None

    def collect_locale_fragments(self, locale_code: str) -> list[dict[str, Any]]:
        fragments: list[dict[str, Any]] = []
        for plugin in self._plugins.values():
            loc_file = plugin.locales_dir / f"{locale_code}.json"
            if not loc_file.exists():
                continue
            try:
                data = json.loads(loc_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    fragments.append(data)
            except Exception as exc:
                logger.warning("Failed to parse plugin locale %s: %s", loc_file, exc)
        return fragments

    # ------------------------------------------------------------------ ZIP Import, Export & Lifecycle (#69)

    def _is_builtin_domain(self, domain: str) -> bool:
        norm = (domain or "").strip().lower()
        if norm in BUILTIN_PLUGIN_DOMAINS:
            return True
        if self.plugins_dir.exists() and (self.plugins_dir / norm).exists():
            return True
        existing = self._plugins.get(norm)
        return existing is not None and not existing.is_custom

    @staticmethod
    def _validate_zip_member_path(raw_name: str) -> PurePosixPath | None:
        if "\x00" in raw_name:
            raise PluginImportError("ZIP archive contains invalid null byte in path.")
        norm_str = raw_name.replace("\\", "/")
        if norm_str.startswith("/") or re.match(r"^[A-Za-z]:", norm_str):
            raise PluginImportError(f"ZIP archive contains unsafe absolute path: {raw_name}")
        parts = [p for p in norm_str.split("/") if p and p != "."]
        if not parts:
            return None
        if any(p == ".." for p in parts):
            raise PluginImportError(f"ZIP archive contains path traversal: {raw_name}")
        if parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
            return None
        return PurePosixPath(*parts)

    def import_plugin_zip(
        self,
        raw_bytes: bytes,
        *,
        overwrite: bool = True,
        allow_unsafe: bool | None = None,
        max_bytes: int | None = None,
    ) -> PluginManifest:
        """Validate and extract a custom domain plugin ZIP into ``data/custom_plugins/<domain>/``."""
        cfg = get_settings()
        limit_bytes = (
            max_bytes
            if max_bytes is not None
            else max(1, int(cfg.max_plugin_upload_mb)) * 1024 * 1024
        )
        if not raw_bytes:
            raise PluginImportError("Uploaded ZIP file is empty.")
        if len(raw_bytes) > limit_bytes:
            raise PluginImportError(
                f"Plugin ZIP exceeds size limit ({len(raw_bytes)} > {limit_bytes} bytes).",
                status_code=413,
            )

        unsafe_allowed = (
            bool(allow_unsafe)
            if allow_unsafe is not None
            else bool(cfg.allow_unsafe_plugin_upload)
        )

        try:
            zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
        except (zipfile.BadZipFile, OSError) as exc:
            raise PluginImportError(f"Invalid ZIP archive: {exc}") from exc

        files_to_extract: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        total_uncompressed = 0
        max_uncompressed = limit_bytes * 5

        with zf:
            for info in zf.infolist():
                # Reject symlinks
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise PluginImportError(f"ZIP archive contains disallowed symlink: {info.filename}")
                rel_path = self._validate_zip_member_path(info.filename)
                if rel_path is None or info.is_dir():
                    continue
                total_uncompressed += int(info.file_size or 0)
                if total_uncompressed > max_uncompressed:
                    raise PluginImportError(
                        "ZIP archive uncompressed size exceeds safety limit.",
                        status_code=413,
                    )
                files_to_extract.append((info, rel_path))

            if not files_to_extract:
                raise PluginImportError("ZIP archive contains no files.")

            # Support both root-level manifest.yaml and single top-level wrapper folder
            has_root_manifest = any(p.as_posix() == "manifest.yaml" for _, p in files_to_extract)
            wrapper_prefix: str | None = None
            if not has_root_manifest:
                top_dirs = {p.parts[0] for _, p in files_to_extract if len(p.parts) > 1}
                if len(top_dirs) == 1 and all(len(p.parts) > 1 for _, p in files_to_extract):
                    candidate_prefix = next(iter(top_dirs))
                    if any(
                        p.as_posix() == f"{candidate_prefix}/manifest.yaml"
                        for _, p in files_to_extract
                    ):
                        wrapper_prefix = candidate_prefix

            normalized_entries: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info, rel_path in files_to_extract:
                stripped = (
                    PurePosixPath(*rel_path.parts[1:])
                    if wrapper_prefix is not None
                    else rel_path
                )
                if not stripped.parts:
                    continue
                normalized_entries.append((info, stripped))

            manifest_entry = next(
                (info for info, p in normalized_entries if p.as_posix() == "manifest.yaml"),
                None,
            )
            if manifest_entry is None:
                raise PluginImportError("Plugin ZIP must contain a 'manifest.yaml' file.")

            if not unsafe_allowed:
                blocked_files = [
                    p.as_posix()
                    for _, p in normalized_entries
                    if p.suffix.lower() in UNSAFE_PLUGIN_UPLOAD_EXTENSIONS
                ]
                if blocked_files:
                    raise PluginImportError(
                        "Unsafe code files are blocked in plugin uploads "
                        f"(ALLOW_UNSAFE_PLUGIN_UPLOAD=false): {', '.join(blocked_files[:5])}"
                    )

            try:
                manifest_raw = yaml.safe_load(zf.read(manifest_entry).decode("utf-8"))
            except Exception as exc:
                raise PluginImportError(f"Failed to parse manifest.yaml: {exc}") from exc

            if not isinstance(manifest_raw, dict):
                raise PluginImportError("manifest.yaml must be a YAML mapping.")

            domain = str(manifest_raw.get("name") or wrapper_prefix or "").strip().lower()
            if not domain or not _DOMAIN_SLUG_RE.match(domain):
                raise PluginImportError(
                    "manifest.yaml 'name' must match ^[a-z][a-z0-9_-]{0,63}$."
                )

            if self._is_builtin_domain(domain):
                raise PluginImportError(
                    f"Cannot overwrite built-in plugin '{domain}'.",
                    status_code=409,
                )

            target_dir = self.custom_plugins_dir / domain
            if target_dir.exists() and not overwrite:
                raise PluginImportError(
                    f"Custom plugin '{domain}' already exists.",
                    status_code=409,
                )

            self.custom_plugins_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.custom_plugins_dir) as tmp_dir_str:
                staging_dir = Path(tmp_dir_str) / domain
                staging_dir.mkdir(parents=True, exist_ok=True)
                staging_resolved = staging_dir.resolve()
                for info, rel_path in normalized_entries:
                    dest = (staging_dir / Path(*rel_path.parts)).resolve()
                    if not dest.is_relative_to(staging_resolved):
                        raise PluginImportError(f"Unsafe extraction path: {rel_path}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(zf.read(info))

                parsed = self._parse_manifest_dir(staging_dir, is_custom=True)
                if parsed is None:
                    raise PluginImportError("Invalid plugin manifest.yaml structure.")

                if target_dir.exists():
                    shutil.rmtree(target_dir)
                shutil.move(str(staging_dir), str(target_dir))

        self.reload_plugins()
        loaded = self.get_plugin(domain)
        if loaded is None:
            raise PluginImportError(f"Failed to load imported plugin '{domain}'.")
        return loaded

    def export_plugin_zip(self, domain: str) -> tuple[str, bytes]:
        """Package an installed custom plugin directory into a downloadable ZIP archive."""
        norm = (domain or "").strip().lower()
        plugin = self.get_plugin(norm)
        if plugin is None:
            raise PluginImportError(f"Unknown plugin '{norm}'.", status_code=404)
        if not plugin.is_custom:
            raise PluginImportError(
                f"Built-in plugin '{norm}' cannot be exported as a custom plugin.",
                status_code=400,
            )
        if not plugin.plugin_dir.is_dir():
            raise PluginImportError(f"Plugin directory for '{norm}' not found.", status_code=404)

        buf = io.BytesIO()
        root_dir = plugin.plugin_dir.resolve()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(root_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                if "__pycache__" in file_path.parts or file_path.name == ".DS_Store":
                    continue
                rel = file_path.relative_to(root_dir)
                arcname = (PurePosixPath(norm) / PurePosixPath(*rel.parts)).as_posix()
                zf.write(file_path, arcname=arcname)
        return f"{norm}.zip", buf.getvalue()

    def delete_custom_plugin(self, domain: str) -> None:
        """Remove an installed custom plugin directory and reload the plugin registry."""
        norm = (domain or "").strip().lower()
        if not norm:
            raise PluginImportError("Plugin domain must not be empty.")
        if self._is_builtin_domain(norm):
            raise PluginImportError(
                f"Built-in plugin '{norm}' cannot be deleted.",
                status_code=400,
            )
        plugin = self.get_plugin(norm)
        target_dir = plugin.plugin_dir if (plugin and plugin.is_custom) else (self.custom_plugins_dir / norm)
        if not target_dir.exists():
            raise PluginImportError(f"Custom plugin '{norm}' not found.", status_code=404)
        shutil.rmtree(target_dir)
        self.reload_plugins()

    async def get_orphaned_domains(self, session: Any) -> list[dict[str, Any]]:
        """Return DB domains (items/categories) whose plugin is no longer registered."""
        from sqlalchemy import func, select
        from app.models.entities import Category, Item

        registered = {p.name for p in self.list_plugins()}
        item_rows = (
            await session.execute(
                select(func.lower(Item.plugin_type), func.count(Item.id))
                .group_by(func.lower(Item.plugin_type))
            )
        ).all()
        cat_rows = (
            await session.execute(
                select(func.lower(Category.plugin_type), func.count(Category.id))
                .group_by(func.lower(Category.plugin_type))
            )
        ).all()

        items_map = {str(k or "").strip().lower(): int(v or 0) for k, v in item_rows if k}
        cats_map = {str(k or "").strip().lower(): int(v or 0) for k, v in cat_rows if k}
        orphaned_names = sorted((set(items_map) | set(cats_map)) - registered)
        return [
            {
                "domain": dom,
                "items_count": items_map.get(dom, 0),
                "categories_count": cats_map.get(dom, 0),
            }
            for dom in orphaned_names
            if dom
        ]

    async def purge_domain_data(
        self,
        session: Any,
        domain: str,
        *,
        allow_active: bool = False,
    ) -> dict[str, int]:
        """Permanently delete all items, stock/transactions, events, categories, and settings for a domain."""
        from sqlalchemy import delete, func, select, update
        from app.models.entities import (
            AmsEventQueue,
            Category,
            Item,
            ItemEvent,
            ItemRating,
            ItemStock,
            PartLensExportQueue,
            PcbAnalysis,
            ProjectBomItem,
            StockTransaction,
            SystemSetting,
        )

        norm = (domain or "").strip().lower()
        if not norm:
            raise PluginImportError("Plugin domain must not be empty.")
        if self._is_builtin_domain(norm):
            raise PluginImportError(
                f"Cannot purge data for built-in plugin '{norm}'.",
                status_code=400,
            )
        if not allow_active and self.get_plugin(norm) is not None:
            raise PluginImportError(
                f"Plugin '{norm}' is still installed; delete the plugin first or pass purge_data=true.",
                status_code=409,
            )

        item_ids = list(
            (
                await session.execute(
                    select(Item.id).where(func.lower(Item.plugin_type) == norm)
                )
            )
            .scalars()
            .all()
        )
        cat_ids = list(
            (
                await session.execute(
                    select(Category.id).where(func.lower(Category.plugin_type) == norm)
                )
            )
            .scalars()
            .all()
        )

        if item_ids:
            await session.execute(
                update(AmsEventQueue)
                .where(AmsEventQueue.matched_item_id.in_(item_ids))
                .values(matched_item_id=None)
            )
            await session.execute(
                update(PcbAnalysis)
                .where(PcbAnalysis.item_id.in_(item_ids))
                .values(item_id=None)
            )
            await session.execute(delete(ItemEvent).where(ItemEvent.item_id.in_(item_ids)))
            await session.execute(delete(ItemRating).where(ItemRating.item_id.in_(item_ids)))
            await session.execute(delete(StockTransaction).where(StockTransaction.item_id.in_(item_ids)))
            await session.execute(delete(ItemStock).where(ItemStock.item_id.in_(item_ids)))
            await session.execute(delete(ProjectBomItem).where(ProjectBomItem.item_id.in_(item_ids)))
            await session.execute(delete(PartLensExportQueue).where(PartLensExportQueue.item_id.in_(item_ids)))
            await session.execute(delete(Item).where(Item.id.in_(item_ids)))

        if cat_ids:
            await session.execute(
                update(Item)
                .where(Item.category_id.in_(cat_ids))
                .values(category_id=None)
            )
            await session.execute(
                update(Category)
                .where(Category.parent_id.in_(cat_ids))
                .values(parent_id=None)
            )
            await session.execute(delete(Category).where(Category.id.in_(cat_ids)))

        await session.execute(
            delete(SystemSetting).where(
                (SystemSetting.key == f"plugin.{norm}.enabled")
                | (SystemSetting.key.like(f"plugin.{norm}.settings.%"))
            )
        )
        await session.commit()
        return {
            "items_deleted": len(item_ids),
            "categories_deleted": len(cat_ids),
        }


@lru_cache
def get_plugin_loader_service() -> PluginLoaderService:
    return PluginLoaderService()
