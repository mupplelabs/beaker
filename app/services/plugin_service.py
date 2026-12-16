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


@dataclass(frozen=True)
class PluginAttributeDef:
    key: str
    attr_type: str = "string"
    label_key: str | None = None
    example: str = ""
    show_in_table: bool = False
    required: bool = False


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
    """Discovers declarative domain plugins under plugins/<domain>/manifest.yaml."""

    def __init__(self, plugins_dir: Path | None = None) -> None:
        self._explicit_plugins_dir = plugins_dir
        self._plugins: dict[str, PluginManifest] = {}
        self.reload_plugins()

    @property
    def plugins_dir(self) -> Path:
        if self._explicit_plugins_dir is not None:
            return self._explicit_plugins_dir
        return get_settings().plugins_dir

    def reload_plugins(self) -> list[PluginManifest]:
        self._plugins.clear()
        root = self.plugins_dir
        if not root.exists():
            return []

        for sub in sorted(root.iterdir()):
            if not sub.is_dir() or sub.name.startswith((".", "_")):
                continue
            manifest_path = sub / "manifest.yaml"
            if not manifest_path.exists():
                continue
            try:
                raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
                if not isinstance(raw, dict):
                    continue
                domain = str(raw.get("name") or sub.name).strip().lower()
                if not domain:
                    continue
                attrs_raw = raw.get("attributes") or []
                attrs: list[PluginAttributeDef] = []
                if isinstance(attrs_raw, list):
                    for entry in attrs_raw:
                        if not isinstance(entry, dict) or not entry.get("key"):
                            continue
                        key = str(entry["key"]).strip()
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
                            )
                        )
                tools_raw = raw.get("tools") or []
                tools_tuple = (
                    tuple(str(t).strip() for t in tools_raw if str(t).strip())
                    if isinstance(tools_raw, list)
                    else ()
                )
                manifest = PluginManifest(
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
                )
                self._plugins[domain] = manifest
            except Exception as exc:
                logger.warning("Failed to load plugin manifest %s: %s", manifest_path, exc)

        return self.list_plugins()

    def list_plugins(self) -> list[PluginManifest]:
        return list(self._plugins.values())

    def get_plugin(self, domain: str) -> PluginManifest | None:
        return self._plugins.get((domain or "").strip().lower())

    def get_table_columns(
        self,
        domain: str,
        t: Any = None,
    ) -> list[dict[str, Any]]:
        """Return manifest-driven attributes flagged show_in_table=True for dynamic inventory rendering."""
        plugin = self.get_plugin(domain)
        if plugin is None:
            return []
        translator = t if callable(t) else (lambda k, **_kw: k)
        cols: list[dict[str, Any]] = []
        for attr in plugin.attributes:
            if not attr.show_in_table:
                continue
            lbl = translator(attr.label_key) if attr.label_key else attr.key
            if not lbl or lbl == attr.label_key:
                lbl = attr.key.replace("_", " ").title()
            cols.append(
                {
                    "key": attr.key,
                    "label": lbl,
                    "type": attr.attr_type,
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
