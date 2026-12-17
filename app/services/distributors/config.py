"""Effective Distributors & Procurement configuration (SystemSetting overrides + .env fallback)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings

if TYPE_CHECKING:
    from app.services.distributors.loader import DistributorLoaderService, DistributorPlugin

SECRET_MASK = "••••••••"
DISTRIBUTOR_STATES_KEY = "DISTRIBUTOR_STATES_JSON"
CUSTOM_SHOP_LINKS_KEY = "CUSTOM_SHOP_LINKS_JSON"

# Built-in attr name -> (SystemSetting key, Settings attribute, ENV key)
SECRET_FIELDS: dict[str, tuple[str, str]] = {
    "digikey_client_id": ("distributors.digikey_client_id", "digikey_client_id"),
    "digikey_client_secret": ("distributors.digikey_client_secret", "digikey_client_secret"),
    "mouser_api_key": ("distributors.mouser_api_key", "mouser_api_key"),
    "tme_api_token": ("distributors.tme_api_token", "tme_api_token"),
    "tme_api_secret": ("distributors.tme_api_secret", "tme_api_secret"),
}

DATASHEET_LANGUAGE_POLICIES = ("prefer_en", "en_only")
DEFAULT_PREFERRED_SHOPS = ("mouser", "digikey", "reichelt", "conrad", "tme", "lcsc")
_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_SHOP_COUNTRY_RE = re.compile(r"^[A-Z]{2,6}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _truthy(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("true", "1", "yes", "on")


def normalize_domain(raw: Any) -> str:
    clean = str(raw or "").strip().lower()
    clean = re.sub(r"^https?://", "", clean)
    clean = clean.split("/", 1)[0].split("?", 1)[0].removeprefix("www.").strip(".")
    return clean


def parse_shop_list(raw: Any) -> list[str]:
    """Normalize a comma/newline separated list (or list) of shop domains."""
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[,\n;\s]+", str(raw or ""))
    out: list[str] = []
    for p in parts:
        clean = normalize_domain(p)
        if clean and re.fullmatch(r"[a-z0-9.-]+", clean) and clean not in out:
            out.append(clean)
    return out[:20]


@dataclass
class ShopLinkEntry:
    id: str
    name: str
    domain: str
    country: str
    search_url_template: str
    enabled: bool = True

    def build_url(self, query: str) -> str:
        enc = quote_plus((query or "").strip())
        return self.search_url_template.replace("{query}", enc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "domain": self.domain,
            "country": self.country,
            "search_url_template": self.search_url_template,
            "enabled": bool(self.enabled),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ShopLinkEntry":
        return cls(
            id=str(data.get("id") or "").strip(),
            name=str(data.get("name") or "").strip(),
            domain=normalize_domain(data.get("domain")),
            country=str(data.get("country") or "DE").strip().upper(),
            search_url_template=str(data.get("search_url_template") or "").strip(),
            enabled=_truthy(data.get("enabled", True)),
        )


DEFAULT_SHOP_LINKS: tuple[ShopLinkEntry, ...] = (
    ShopLinkEntry(
        id="mouser",
        name="Mouser Electronics",
        domain="mouser.de",
        country="DE",
        search_url_template="https://www.mouser.de/c/?q={query}",
        enabled=True,
    ),
    ShopLinkEntry(
        id="digikey",
        name="DigiKey",
        domain="digikey.de",
        country="DE",
        search_url_template="https://www.digikey.de/de/products/result?keywords={query}",
        enabled=True,
    ),
    ShopLinkEntry(
        id="reichelt",
        name="Reichelt Elektronik",
        domain="reichelt.de",
        country="DE",
        search_url_template="https://www.reichelt.de/index.html?ACTION=446&SEARCH={query}",
        enabled=True,
    ),
    ShopLinkEntry(
        id="conrad",
        name="Conrad Elektronik",
        domain="conrad.de",
        country="DE",
        search_url_template="https://www.conrad.de/de/search.html?search={query}",
        enabled=True,
    ),
    ShopLinkEntry(
        id="tme",
        name="TME",
        domain="tme.eu",
        country="DE",
        search_url_template="https://www.tme.eu/de/katalog/?search={query}",
        enabled=True,
    ),
    ShopLinkEntry(
        id="lcsc",
        name="LCSC",
        domain="lcsc.com",
        country="CN",
        search_url_template="https://www.lcsc.com/search?q={query}",
        enabled=True,
    ),
)


def default_shop_links() -> list[ShopLinkEntry]:
    return [ShopLinkEntry(**entry.to_dict()) for entry in DEFAULT_SHOP_LINKS]


def _legacy_template_for_domain(domain: str, lang: str = "de") -> tuple[str, str]:
    d = domain.lower()
    if "mouser" in d:
        return ("Mouser Electronics", f"https://www.{d}/c/?q={{query}}")
    if "digikey" in d:
        return ("DigiKey", f"https://www.{d}/{lang}/products/result?keywords={{query}}")
    if "reichelt" in d:
        return ("Reichelt Elektronik", f"https://www.{d}/index.html?ACTION=446&SEARCH={{query}}")
    if "conrad" in d:
        return ("Conrad Elektronik", f"https://www.{d}/{lang}/search.html?search={{query}}")
    if "tme" in d:
        return ("TME", f"https://www.tme.eu/{lang}/katalog/?search={{query}}")
    if "lcsc" in d:
        return ("LCSC", "https://www.lcsc.com/search?q={query}")
    return (d, f"https://duckduckgo.com/?q=site%3A{quote_plus(d)}+{{query}}")


def validate_shop_link_input(
    *,
    name: str,
    domain: str,
    country: str = "DE",
    search_url_template: str,
    enabled: bool = True,
    shop_id: str | None = None,
    existing_ids: set[str] | None = None,
) -> ShopLinkEntry:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Shop name is required.")
    if len(clean_name) > 80:
        raise ValueError("Shop name must be at most 80 characters.")

    clean_domain = normalize_domain(domain)
    if not clean_domain or not _DOMAIN_RE.match(clean_domain):
        raise ValueError("Valid shop domain is required (e.g. conrad.de or berrybase.de).")

    clean_country = (country or "DE").strip().upper()
    if not _SHOP_COUNTRY_RE.match(clean_country):
        raise ValueError("Shop country must be a 2-6 letter code (e.g. DE, AT, CH, EU).")

    clean_tpl = (search_url_template or "").strip()
    if clean_tpl and not re.match(r"^https?://", clean_tpl, flags=re.IGNORECASE):
        clean_tpl = "https://" + clean_tpl.lstrip("/")
    if not re.match(r"^https?://", clean_tpl, flags=re.IGNORECASE):
        raise ValueError("Search URL template must start with http:// or https://.")
    if "{query}" not in clean_tpl:
        raise ValueError("Search URL template must contain the {query} placeholder.")

    if shop_id:
        final_id = shop_id.strip().lower()
    else:
        base_slug = _SLUG_RE.sub("-", clean_name.lower()).strip("-") or _SLUG_RE.sub(
            "-", clean_domain.split(".")[0].lower()
        ).strip("-") or "shop"
        taken = existing_ids or set()
        final_id = base_slug
        idx = 2
        while final_id in taken:
            final_id = f"{base_slug}-{idx}"
            idx += 1

    return ShopLinkEntry(
        id=final_id,
        name=clean_name,
        domain=clean_domain,
        country=clean_country,
        search_url_template=clean_tpl,
        enabled=bool(enabled),
    )


def parse_shop_links_json(raw: Any) -> list[ShopLinkEntry] | None:
    if not isinstance(raw, list):
        return None
    entries: list[ShopLinkEntry] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            entry = validate_shop_link_input(
                name=str(item.get("name") or item.get("domain") or ""),
                domain=str(item.get("domain") or ""),
                country=str(item.get("country") or "DE"),
                search_url_template=str(item.get("search_url_template") or ""),
                enabled=_truthy(item.get("enabled", True)),
                shop_id=str(item.get("id") or "") or None,
                existing_ids=seen_ids,
            )
        except ValueError:
            continue
        if entry.id in seen_ids:
            continue
        seen_ids.add(entry.id)
        entries.append(entry)
    return entries


@dataclass
class EffectiveDistributorConfig:
    digikey_client_id: str = ""
    digikey_client_secret: str = ""
    mouser_api_key: str = ""
    tme_api_token: str = ""
    tme_api_secret: str = ""
    credentials: dict[str, str] = field(default_factory=dict)
    provider_states: dict[str, bool] = field(default_factory=dict)
    shop_country: str = "DE"
    shop_currency: str = "EUR"
    shop_links: list[ShopLinkEntry] = field(default_factory=default_shop_links)
    preferred_shops: list[str] = field(default_factory=list)
    auto_cache_datasheets: bool = False
    datasheet_language_policy: str = "prefer_en"
    price_search_backend: str = "links"
    searxng_url: str = ""
    timeout_seconds: float = 10.0
    datasheet_max_mb: int = 25

    def __post_init__(self) -> None:
        builtin_pairs = (
            ("DIGIKEY_CLIENT_ID", "digikey_client_id"),
            ("DIGIKEY_CLIENT_SECRET", "digikey_client_secret"),
            ("MOUSER_API_KEY", "mouser_api_key"),
            ("TME_API_TOKEN", "tme_api_token"),
            ("TME_API_SECRET", "tme_api_secret"),
        )
        for env_key, attr in builtin_pairs:
            attr_val = str(getattr(self, attr, "") or "").strip()
            cred_val = str(self.credentials.get(env_key, "") or "").strip()
            merged = attr_val or cred_val
            setattr(self, attr, merged)
            if merged:
                self.credentials[env_key] = merged
            else:
                self.credentials.setdefault(env_key, "")

        # Legacy dataclass construction fallback when `preferred_shops` is passed directly in tests
        if self.preferred_shops and [s.to_dict() for s in self.shop_links] == [
            s.to_dict() for s in DEFAULT_SHOP_LINKS
        ]:
            derived: list[ShopLinkEntry] = []
            used: set[str] = set()
            for dom in parse_shop_list(self.preferred_shops):
                label, tpl = _legacy_template_for_domain(dom, self.language)
                slug = _SLUG_RE.sub("-", dom).strip("-")
                while slug in used:
                    slug += "-x"
                used.add(slug)
                derived.append(
                    ShopLinkEntry(
                        id=slug,
                        name=label,
                        domain=dom,
                        country=self.shop_country,
                        search_url_template=tpl,
                        enabled=True,
                    )
                )
            self.shop_links = derived

    def get_credential(self, key: str) -> str:
        norm = (key or "").strip()
        if not norm:
            return ""
        upper = norm.upper()
        if upper in self.credentials and self.credentials[upper]:
            return str(self.credentials[upper]).strip()
        lower = norm.lower()
        val = self.__dict__.get(lower, "")
        return str(val or "").strip()

    def set_credential(self, env_key: str, value: str) -> None:
        upper = env_key.strip().upper()
        clean = str(value or "").strip()
        self.credentials[upper] = clean
        lower = upper.lower()
        if lower in SECRET_FIELDS:
            setattr(self, lower, clean)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        creds = self.__dict__.get("credentials") or {}
        upper = name.upper()
        if upper in creds:
            return creds[upper]
        raise AttributeError(f"{self.__class__.__name__!r} has no attribute {name!r}")

    @property
    def digikey_configured(self) -> bool:
        return bool(
            self.get_credential("DIGIKEY_CLIENT_ID")
            and self.get_credential("DIGIKEY_CLIENT_SECRET")
        )

    @property
    def mouser_configured(self) -> bool:
        return bool(self.get_credential("MOUSER_API_KEY"))

    @property
    def tme_configured(self) -> bool:
        return bool(
            self.get_credential("TME_API_TOKEN") and self.get_credential("TME_API_SECRET")
        )

    @property
    def language(self) -> str:
        return "de" if self.shop_country in ("DE", "AT", "CH", "LI", "LU") else "en"

    @property
    def enabled_shop_links(self) -> list[ShopLinkEntry]:
        return [entry for entry in self.shop_links if entry.enabled]

    def has(self, name: str) -> bool:
        return bool(self.get_credential(name))

    def masked(self, name: str) -> str:
        return SECRET_MASK if self.has(name) else ""

    def is_provider_enabled(self, provider_id: str, *, default: bool = True) -> bool:
        pid = (provider_id or "").strip().lower()
        if pid in self.provider_states:
            return bool(self.provider_states[pid])
        return bool(default)

    def is_provider_configured(self, plugin_or_id: "DistributorPlugin | str") -> bool:
        from app.services.distributors.loader import DistributorPlugin, get_distributor_loader_service

        if isinstance(plugin_or_id, DistributorPlugin):
            plugin = plugin_or_id
        else:
            pid = (plugin_or_id or "").strip().lower()
            plugin = get_distributor_loader_service().get_plugin(pid)
            if plugin is None:
                if pid == "lcsc":
                    return True
                return bool(getattr(self, f"{pid}_configured", False))
        if not plugin.credential_fields:
            return True
        return all(bool(self.get_credential(f.env_key)) for f in plugin.credential_fields)

    def provider_configured(self, provider: str) -> bool:
        return self.is_provider_configured(provider)

    def provider_status(self, plugin: "DistributorPlugin") -> str:
        if not self.is_provider_enabled(plugin.id, default=plugin.enabled_by_default):
            return "disabled"
        if not self.is_provider_configured(plugin):
            return "not_configured"
        return "active"


async def get_effective_distributor_config(
    session: AsyncSession,
    *,
    loader: "DistributorLoaderService | None" = None,
) -> EffectiveDistributorConfig:
    from app.services.distributors.loader import get_distributor_loader_service
    from app.services.settings_service import SettingsService

    svc = loader or get_distributor_loader_service()
    env = get_settings()
    rows = await SettingsService.get_all_db_rows(session)

    def _val(key: str, env_default: Any) -> Any:
        row = rows.get(key)
        if row is None or row.value_json is None:
            return env_default
        return row.value_json

    credentials: dict[str, str] = {}
    for cred in svc.all_credential_fields():
        env_fallback = getattr(env, cred.form_name, None)
        if env_fallback is None:
            env_fallback = os.environ.get(cred.env_key, "")
        credentials[cred.env_key] = str(_val(cred.setting_key, env_fallback) or "").strip()

    # Ensure built-in credentials are always populated even if a custom loader dir is used in tests
    for attr, (key, env_attr) in SECRET_FIELDS.items():
        upper = attr.upper()
        if upper not in credentials:
            credentials[upper] = str(_val(key, getattr(env, env_attr, "")) or "").strip()

    # Activation states: plugin defaults -> DISTRIBUTOR_STATES_JSON -> distributor.<id>.enabled
    states: dict[str, bool] = {p.id: p.enabled_by_default for p in svc.list_plugins()}
    states_row = rows.get(DISTRIBUTOR_STATES_KEY)
    if states_row and isinstance(states_row.value_json, dict):
        for pid, flag in states_row.value_json.items():
            states[str(pid).strip().lower()] = _truthy(flag)
    for rkey, row in rows.items():
        if rkey.startswith("distributor.") and rkey.endswith(".enabled"):
            pid = rkey.removeprefix("distributor.").removesuffix(".enabled").strip().lower()
            if pid:
                states[pid] = _truthy(row.value_json)

    country = str(_val("distributors.shop_country", env.shop_country) or "DE").strip().upper()
    shop_country = country if _COUNTRY_RE.match(country) else "DE"
    currency = str(_val("distributors.shop_currency", env.shop_currency) or "EUR").strip().upper()
    shop_currency = currency if _CURRENCY_RE.match(currency) else "EUR"

    shop_links_row = rows.get(CUSTOM_SHOP_LINKS_KEY)
    parsed_links = parse_shop_links_json(shop_links_row.value_json) if shop_links_row else None
    shop_links = parsed_links if parsed_links is not None else default_shop_links()

    policy = str(
        _val("distributors.datasheet_language_policy", env.datasheet_language_policy) or "prefer_en"
    ).strip()
    backend = str(_val("distributors.price_search_backend", env.price_search_backend) or "links")

    return EffectiveDistributorConfig(
        credentials=credentials,
        provider_states=states,
        shop_country=shop_country,
        shop_currency=shop_currency,
        shop_links=shop_links,
        auto_cache_datasheets=_truthy(
            _val("distributors.auto_cache_datasheets", env.datasheet_auto_cache)
        ),
        datasheet_language_policy=policy if policy in DATASHEET_LANGUAGE_POLICIES else "prefer_en",
        price_search_backend=backend if backend in ("links", "searxng") else "links",
        searxng_url=str(_val("distributors.searxng_url", env.searxng_url) or "").strip().rstrip("/"),
        timeout_seconds=float(env.distributor_timeout_seconds),
        datasheet_max_mb=int(env.datasheet_max_mb),
    )


async def save_distributor_settings(
    session: AsyncSession,
    *,
    form: dict[str, str],
    user_id: int | None,
    loader: "DistributorLoaderService | None" = None,
) -> EffectiveDistributorConfig:
    """Persist /admin form values (region, credentials, activation states)."""
    from app.services.distributors.loader import get_distributor_loader_service
    from app.services.settings_service import SettingsService

    svc = loader or get_distributor_loader_service()
    existing = await get_effective_distributor_config(session, loader=svc)
    updates: dict[str, Any] = {}
    secret_flags: dict[str, bool] = {}

    for cred in svc.all_credential_fields():
        fname = cred.form_name
        if _truthy(form.get(f"clear_{fname}")):
            updates[cred.setting_key] = ""
            secret_flags[cred.setting_key] = cred.is_secret
            continue
        submitted = str(form.get(fname) if fname in form else form.get(cred.env_key, "") or "").strip()
        if submitted and submitted != SECRET_MASK:
            updates[cred.setting_key] = submitted
            secret_flags[cred.setting_key] = cred.is_secret

    new_states = dict(existing.provider_states)
    states_changed = False
    for plugin in svc.list_plugins():
        pid = plugin.id
        present_key = f"present_enabled_{pid}"
        enabled_key = f"enabled_{pid}"
        if present_key in form:
            flag = _truthy(form.get(enabled_key, "false"))
            new_states[pid] = flag
            updates[f"distributor.{pid}.enabled"] = flag
            states_changed = True
        elif enabled_key in form:
            flag = _truthy(form.get(enabled_key))
            new_states[pid] = flag
            updates[f"distributor.{pid}.enabled"] = flag
            states_changed = True
    if states_changed:
        updates[DISTRIBUTOR_STATES_KEY] = new_states

    country = str(form.get("shop_country") or existing.shop_country).strip().upper()
    if not _COUNTRY_RE.match(country):
        raise ValueError("SHOP_COUNTRY must be a 2-letter ISO country code (e.g. DE).")
    currency = str(form.get("shop_currency") or existing.shop_currency).strip().upper()
    if not _CURRENCY_RE.match(currency):
        raise ValueError("SHOP_CURRENCY must be a 3-letter ISO currency code (e.g. EUR).")
    policy = str(form.get("datasheet_language_policy") or existing.datasheet_language_policy).strip()
    if policy not in DATASHEET_LANGUAGE_POLICIES:
        raise ValueError("DATASHEET_LANGUAGE_POLICY must be 'prefer_en' or 'en_only'.")
    backend = str(form.get("price_search_backend") or existing.price_search_backend or "links").strip()
    searxng_url = (
        str(form.get("searxng_url") if "searxng_url" in form else existing.searxng_url or "")
        .strip()
        .rstrip("/")
    )
    if searxng_url and not re.match(r"^https?://", searxng_url):
        raise ValueError("SearXNG URL must start with http:// or https://.")

    auto_cache = (
        _truthy(form.get("auto_cache_datasheets"))
        if ("auto_cache_datasheets" in form or "present_auto_cache" in form)
        else False
    )

    updates.update(
        {
            "distributors.shop_country": country,
            "distributors.shop_currency": currency,
            "distributors.auto_cache_datasheets": auto_cache,
            "distributors.datasheet_language_policy": policy,
            "distributors.price_search_backend": backend if backend in ("links", "searxng") else "links",
            "distributors.searxng_url": searxng_url,
        }
    )
    if "preferred_shops" in form:
        updates["distributors.preferred_shops"] = parse_shop_list(form.get("preferred_shops"))

    for key, val in updates.items():
        await SettingsService.set_setting(
            session,
            key=key,
            value=val,
            user_id=user_id,
            is_secret=secret_flags.get(key),
        )
    await session.commit()
    return await get_effective_distributor_config(session, loader=svc)


async def set_distributor_enabled(
    session: AsyncSession,
    *,
    provider_id: str,
    enabled: bool | None = None,
    user_id: int | None = None,
    loader: "DistributorLoaderService | None" = None,
) -> EffectiveDistributorConfig:
    from app.services.distributors.loader import get_distributor_loader_service
    from app.services.settings_service import SettingsService

    svc = loader or get_distributor_loader_service()
    pid = (provider_id or "").strip().lower()
    plugin = svc.get_plugin(pid)
    if plugin is None:
        raise ValueError(f"Unknown distributor plugin '{provider_id}'.")

    cfg = await get_effective_distributor_config(session, loader=svc)
    current = cfg.is_provider_enabled(pid, default=plugin.enabled_by_default)
    target = (not current) if enabled is None else bool(enabled)
    states = dict(cfg.provider_states)
    states[pid] = target

    await SettingsService.update_many(
        session,
        {
            DISTRIBUTOR_STATES_KEY: states,
            f"distributor.{pid}.enabled": target,
        },
        user_id=user_id,
    )
    return await get_effective_distributor_config(session, loader=svc)


async def _persist_shop_links(
    session: AsyncSession,
    links: list[ShopLinkEntry],
    *,
    user_id: int | None,
) -> EffectiveDistributorConfig:
    from app.services.settings_service import SettingsService

    await SettingsService.update_many(
        session,
        {CUSTOM_SHOP_LINKS_KEY: [entry.to_dict() for entry in links]},
        user_id=user_id,
    )
    return await get_effective_distributor_config(session)


async def add_shop_link(
    session: AsyncSession,
    *,
    name: str,
    domain: str,
    country: str = "DE",
    search_url_template: str,
    enabled: bool = True,
    user_id: int | None = None,
) -> EffectiveDistributorConfig:
    cfg = await get_effective_distributor_config(session)
    existing_ids = {s.id for s in cfg.shop_links}
    entry = validate_shop_link_input(
        name=name,
        domain=domain,
        country=country,
        search_url_template=search_url_template,
        enabled=enabled,
        existing_ids=existing_ids,
    )
    links = list(cfg.shop_links) + [entry]
    return await _persist_shop_links(session, links, user_id=user_id)


async def update_shop_link(
    session: AsyncSession,
    *,
    shop_id: str,
    name: str,
    domain: str,
    country: str,
    search_url_template: str,
    enabled: bool = True,
    user_id: int | None = None,
) -> EffectiveDistributorConfig:
    cfg = await get_effective_distributor_config(session)
    target_id = (shop_id or "").strip().lower()
    updated: list[ShopLinkEntry] = []
    found = False
    for item in cfg.shop_links:
        if item.id == target_id:
            found = True
            updated.append(
                validate_shop_link_input(
                    name=name,
                    domain=domain,
                    country=country,
                    search_url_template=search_url_template,
                    enabled=enabled,
                    shop_id=item.id,
                )
            )
        else:
            updated.append(item)
    if not found:
        raise ValueError(f"Shop link '{shop_id}' not found.")
    return await _persist_shop_links(session, updated, user_id=user_id)


async def toggle_shop_link(
    session: AsyncSession,
    *,
    shop_id: str,
    enabled: bool | None = None,
    user_id: int | None = None,
) -> EffectiveDistributorConfig:
    cfg = await get_effective_distributor_config(session)
    target_id = (shop_id or "").strip().lower()
    found = False
    for item in cfg.shop_links:
        if item.id == target_id:
            found = True
            item.enabled = (not item.enabled) if enabled is None else bool(enabled)
            break
    if not found:
        raise ValueError(f"Shop link '{shop_id}' not found.")
    return await _persist_shop_links(session, cfg.shop_links, user_id=user_id)


async def delete_shop_link(
    session: AsyncSession,
    *,
    shop_id: str,
    user_id: int | None = None,
) -> EffectiveDistributorConfig:
    cfg = await get_effective_distributor_config(session)
    target_id = (shop_id or "").strip().lower()
    remaining = [item for item in cfg.shop_links if item.id != target_id]
    if len(remaining) == len(cfg.shop_links):
        raise ValueError(f"Shop link '{shop_id}' not found.")
    return await _persist_shop_links(session, remaining, user_id=user_id)


async def reset_shop_links(
    session: AsyncSession,
    *,
    user_id: int | None = None,
) -> EffectiveDistributorConfig:
    return await _persist_shop_links(session, default_shop_links(), user_id=user_id)
