"""Plugin loader for API-backed distributor providers (built-in + data/custom_distributors)."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import importlib.util
import inspect
import logging
from pathlib import Path
import re
import sys
from typing import Any, Callable

import httpx
import yaml

from app.config import get_settings
from app.services.distributors.base import (
    DistributorError,
    DistributorOffer,
    ProviderResult,
    ProviderTestOutcome,
    cache_get,
    cache_set,
    describe_error,
)

logger = logging.getLogger(__name__)

_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
BUILTIN_PLUGINS_DIR = Path(__file__).resolve().parent / "plugins"
BUILTIN_ORDER = ("digikey", "mouser", "tme", "lcsc")


@dataclass(frozen=True)
class CredentialFieldSpec:
    env_key: str
    label: str
    is_secret: bool = True

    @property
    def form_name(self) -> str:
        return self.env_key.lower()

    @property
    def setting_key(self) -> str:
        return f"distributors.{self.env_key.lower()}"


@dataclass
class DistributorPlugin:
    id: str
    name: str
    description: str
    enabled_by_default: bool = True
    supports_datasheet: bool = False
    credential_fields: tuple[CredentialFieldSpec, ...] = field(default_factory=tuple)
    countries: tuple[str, ...] = field(default_factory=tuple)
    currency: str = "EUR"
    bundle_dir: Path = field(default_factory=Path)
    is_custom: bool = False
    _search_fn: Callable[..., Any] | None = field(default=None, repr=False)
    _test_fn: Callable[..., Any] | None = field(default=None, repr=False)
    _resolve_datasheet_fn: Callable[..., Any] | None = field(default=None, repr=False)

    @property
    def requires_credentials(self) -> bool:
        return bool(self.credential_fields)

    async def invoke_search(
        self, query: str, settings: Any, *, limit: int = 5
    ) -> list[DistributorOffer]:
        if self._search_fn is None:
            raise DistributorError(f"Distributor plugin '{self.id}' has no search() coroutine.")
        sig = inspect.signature(self._search_fn)
        accepts_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if "limit" in sig.parameters or accepts_var_kw:
            raw_offers = await self._search_fn(query, settings, limit=limit)
        else:
            raw_offers = await self._search_fn(query, settings)
        offers: list[DistributorOffer] = []
        for item in (raw_offers or [])[:limit]:
            if isinstance(item, DistributorOffer):
                offers.append(item.finalize())
            elif isinstance(item, dict):
                item.setdefault("distributor", self.name)
                offers.append(DistributorOffer(**item).finalize())
        return offers

    async def search(
        self, query: str, settings: Any, *, limit: int = 5
    ) -> ProviderResult:
        configured = settings.is_provider_configured(self)
        result = ProviderResult(
            provider=self.id,
            label=self.name,
            configured=configured,
        )
        q = (query or "").strip()
        if not configured:
            result.ok = False
            result.error = "not_configured"
            return result
        if not q:
            return result
        key = (
            self.id,
            q.lower(),
            limit,
            getattr(settings, "shop_country", "DE"),
            getattr(settings, "shop_currency", "EUR"),
        )
        cached = cache_get(key)
        if cached is not None:
            result.offers = [o.model_copy(deep=True) for o in cached]
            return result
        try:
            offers = await self.invoke_search(q, settings, limit=limit)
        except (httpx.HTTPError, DistributorError, ValueError, KeyError, TypeError) as exc:
            result.ok = False
            result.error = describe_error(exc)
            return result
        cache_set(key, offers)
        result.offers = offers
        return result

    async def test_connection(self, settings: Any) -> ProviderTestOutcome:
        configured = settings.is_provider_configured(self)
        if not configured:
            return ProviderTestOutcome(
                provider=self.id,
                ok=False,
                configured=False,
                message="not_configured",
            )
        if self._test_fn is None:
            res = await self.search("NE555", settings, limit=1)
            if not res.ok:
                return ProviderTestOutcome(
                    provider=self.id,
                    ok=False,
                    configured=True,
                    message=res.error or "error",
                )
            return ProviderTestOutcome(
                provider=self.id,
                ok=True,
                configured=True,
                message=f"{len(res.offers)} result(s) for NE555",
            )
        try:
            raw = await self._test_fn(settings)
        except (httpx.HTTPError, DistributorError, ValueError, KeyError, TypeError) as exc:
            return ProviderTestOutcome(
                provider=self.id,
                ok=False,
                configured=True,
                message=describe_error(exc),
            )
        if isinstance(raw, ProviderTestOutcome):
            return raw
        if isinstance(raw, bool):
            return ProviderTestOutcome(
                provider=self.id,
                ok=raw,
                configured=True,
                message="OK" if raw else "connection test failed",
            )
        if isinstance(raw, dict):
            ok = bool(raw.get("ok", True))
            return ProviderTestOutcome(
                provider=self.id,
                ok=ok,
                configured=bool(raw.get("configured", True)),
                message=str(raw.get("message") or ("OK" if ok else "error")),
            )
        return ProviderTestOutcome(
            provider=self.id,
            ok=True,
            configured=True,
            message=str(raw or "OK"),
        )

    async def resolve_datasheet_url(
        self, offer: DistributorOffer, settings: Any
    ) -> str | None:
        if self._resolve_datasheet_fn is None:
            return None
        return await self._resolve_datasheet_fn(offer, settings)


class DistributorLoaderService:
    """Discovers built-in and user-supplied API distributor plugins."""

    def __init__(
        self,
        *,
        builtin_dir: Path | None = None,
        custom_dir: Path | None = None,
    ) -> None:
        self._builtin_dir = builtin_dir
        self._custom_dir = custom_dir
        self._plugins: dict[str, DistributorPlugin] = {}
        self.reload_plugins()

    @property
    def builtin_dir(self) -> Path:
        return self._builtin_dir if self._builtin_dir is not None else BUILTIN_PLUGINS_DIR

    @property
    def custom_dir(self) -> Path:
        return (
            self._custom_dir
            if self._custom_dir is not None
            else get_settings().custom_distributors_dir
        )

    def reload_plugins(self) -> list[DistributorPlugin]:
        clear_cache_on_reload = len(self._plugins) > 0
        loaded: dict[str, DistributorPlugin] = {}
        for directory, is_custom in ((self.builtin_dir, False), (self.custom_dir, True)):
            if not directory.is_dir():
                continue
            for child in sorted(directory.iterdir(), key=lambda p: p.name):
                if not child.is_dir() or child.name.startswith((".", "_")):
                    continue
                manifest_path = child / "distributor.yaml"
                provider_path = child / "provider.py"
                if not manifest_path.is_file() or not provider_path.is_file():
                    continue
                plugin = self._load_bundle(child, is_custom=is_custom)
                if plugin is not None:
                    loaded[plugin.id] = plugin

        ordered_ids = sorted(
            loaded,
            key=lambda pid: (
                loaded[pid].is_custom,
                BUILTIN_ORDER.index(pid) if pid in BUILTIN_ORDER else 99,
                pid,
            ),
        )
        self._plugins = {pid: loaded[pid] for pid in ordered_ids}
        if clear_cache_on_reload:
            from app.services.distributors.base import clear_cache

            clear_cache()
        return list(self._plugins.values())

    def list_plugins(self) -> list[DistributorPlugin]:
        return list(self._plugins.values())

    def get_plugin(self, plugin_id: str) -> DistributorPlugin | None:
        return self._plugins.get((plugin_id or "").strip().lower())

    def plugin_ids(self) -> tuple[str, ...]:
        return tuple(self._plugins.keys())

    def all_credential_fields(self) -> list[CredentialFieldSpec]:
        seen: set[str] = set()
        out: list[CredentialFieldSpec] = []
        for plugin in self._plugins.values():
            for cred in plugin.credential_fields:
                if cred.env_key not in seen:
                    seen.add(cred.env_key)
                    out.append(cred)
        return out

    def _load_bundle(self, bundle_dir: Path, *, is_custom: bool) -> DistributorPlugin | None:
        manifest_path = bundle_dir / "distributor.yaml"
        provider_path = bundle_dir / "provider.py"
        try:
            raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                raise ValueError("distributor.yaml must contain a YAML mapping.")
            plugin_id = str(raw.get("id") or bundle_dir.name).strip().lower()
            if not _PLUGIN_ID_RE.match(plugin_id):
                raise ValueError(f"Invalid distributor plugin id '{plugin_id}'.")
            name = str(raw.get("name") or plugin_id).strip()
            description = str(raw.get("description") or "").strip()
            enabled_by_default = bool(raw.get("enabled_by_default", True))
            supports_datasheet = bool(raw.get("supports_datasheet", False))
            currency = str(raw.get("currency") or "EUR").strip().upper()

            raw_countries = raw.get("countries") or []
            countries = tuple(
                str(c).strip().upper()
                for c in (raw_countries if isinstance(raw_countries, list) else [])
                if str(c).strip()
            )

            creds: list[CredentialFieldSpec] = []
            for item in raw.get("credential_fields") or []:
                if not isinstance(item, dict):
                    continue
                env_key = str(item.get("env_key") or "").strip().upper()
                if not _ENV_KEY_RE.match(env_key):
                    raise ValueError(f"Invalid credential env_key '{env_key}' in '{plugin_id}'.")
                label = str(item.get("label") or env_key).strip()
                is_secret = bool(item.get("is_secret", True))
                creds.append(CredentialFieldSpec(env_key=env_key, label=label, is_secret=is_secret))

            mod_name = f"beaker_distributor_plugin_{'custom' if is_custom else 'builtin'}_{plugin_id}"
            spec = importlib.util.spec_from_file_location(mod_name, provider_path)
            if spec is None or spec.loader is None:
                raise ValueError(f"Cannot load provider.py for '{plugin_id}'.")
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)

            search_fn = getattr(module, "search", None)
            test_fn = getattr(module, "test_connection", None)
            resolve_ds_fn = getattr(module, "resolve_datasheet_url", None)
            if not callable(search_fn) or not inspect.iscoroutinefunction(search_fn):
                raise ValueError(f"provider.py in '{plugin_id}' must define 'async def search(query, settings)'.")
            if test_fn is not None and not inspect.iscoroutinefunction(test_fn):
                raise ValueError(
                    f"provider.py in '{plugin_id}' must define 'async def test_connection(settings)'."
                )
            if resolve_ds_fn is not None and not inspect.iscoroutinefunction(resolve_ds_fn):
                resolve_ds_fn = None

            return DistributorPlugin(
                id=plugin_id,
                name=name,
                description=description,
                enabled_by_default=enabled_by_default,
                supports_datasheet=supports_datasheet,
                credential_fields=tuple(creds),
                countries=countries,
                currency=currency,
                bundle_dir=bundle_dir,
                is_custom=is_custom,
                _search_fn=search_fn,
                _test_fn=test_fn,
                _resolve_datasheet_fn=resolve_ds_fn,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Skipping invalid distributor plugin at %s: %s", bundle_dir, exc)
            return None


@lru_cache
def get_distributor_loader_service() -> DistributorLoaderService:
    return DistributorLoaderService()
