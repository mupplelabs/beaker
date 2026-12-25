from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import json
import logging
from pathlib import Path
from typing import Any

import yaml

from app.config import get_settings
from app.services.icon_service import resolve_icon_name

logger = logging.getLogger(__name__)


VALID_VIEW_MODES: tuple[str, ...] = ("list", "grid", "shelf")
DEFAULT_ITEM_ROW_ACTIONS: tuple[str, ...] = ("stock_adjust", "detail", "qr")
VALID_CAPTURE_MODES: tuple[str, ...] = ("photo", "text", "manual", "barcode")
DEFAULT_CAPTURE_MODES: tuple[str, ...] = ("photo", "text", "manual")
VALID_TRACKING_MODES: tuple[str, ...] = ("count", "fill_level", "capacity")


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


@dataclass(frozen=True)
class PluginCardConfig:
    subtitle: str | None = None
    badges: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class PluginViewsConfig:
    enabled: tuple[str, ...] = ("list",)
    default: str = "list"
    card: PluginCardConfig = field(default_factory=PluginCardConfig)


@dataclass(frozen=True)
class PluginActionsConfig:
    item_row: tuple[str, ...] = DEFAULT_ITEM_ROW_ACTIONS


@dataclass(frozen=True)
class PluginCaptureConfig:
    modes: tuple[str, ...] = DEFAULT_CAPTURE_MODES
    default: str = "photo"
    barcode_target: str | None = None


@dataclass(frozen=True)
class PluginTrackingConfig:
    mode: str = "count"
    capacity_attr: str | None = None
    remaining_attr: str | None = None
    consume_steps: tuple[float, ...] = field(default_factory=tuple)
    unit: str | None = None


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
    capture: PluginCaptureConfig = field(default_factory=PluginCaptureConfig)
    tracking: PluginTrackingConfig = field(default_factory=PluginTrackingConfig)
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
                    attrs.append(
                        PluginAttributeDef(
                            key=key,
                            attr_type=str(entry.get("type") or "string").strip(),
                            label_key=str(entry["label_key"]).strip()
                            if entry.get("label_key")
                            else f"plugins.{domain}.attributes.{key}",
                            example=str(entry.get("example") or ""),
                            show_in_table=bool(entry.get("show_in_table", False)),
                            required=bool(entry.get("required", False)),
                            options=options_tuple,
                            unit=str(entry.get("unit") or "").strip(),
                            placeholder=str(entry.get("placeholder") or "").strip(),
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
            views_cfg = PluginViewsConfig(
                enabled=tuple(enabled_list),
                default=default_view,
                card=PluginCardConfig(subtitle=subtitle, badges=badges_tuple),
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
                capture=capture_cfg,
                tracking=tracking_cfg,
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

        return self.list_plugins()

    def list_plugins(self) -> list[PluginManifest]:
        return list(self._plugins.values())

    def get_plugin(self, domain: str) -> PluginManifest | None:
        return self._plugins.get((domain or "").strip().lower())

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
                    "is_footprint": attr.attr_type == "footprint"
                    or attr.key in ("package", "footprint"),
                }
            )
        return cols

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


@lru_cache
def get_plugin_loader_service() -> PluginLoaderService:
    return PluginLoaderService()
