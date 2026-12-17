"""Effective Distributors & Procurement configuration (SystemSetting overrides + .env fallback)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings

SECRET_MASK = "••••••••"

# form/attr name -> (SystemSetting key, Settings attribute)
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
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _truthy(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("true", "1", "yes", "on")


def parse_shop_list(raw: Any) -> list[str]:
    """Normalize a comma/newline separated list (or list) of shop domains."""
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[,\n;\s]+", str(raw or ""))
    out: list[str] = []
    for p in parts:
        clean = p.strip().lower()
        clean = re.sub(r"^https?://", "", clean)
        clean = clean.removeprefix("www.").strip("/")
        if clean and re.fullmatch(r"[a-z0-9.-]+", clean) and clean not in out:
            out.append(clean)
    return out[:20]


@dataclass
class EffectiveDistributorConfig:
    digikey_client_id: str = ""
    digikey_client_secret: str = ""
    mouser_api_key: str = ""
    tme_api_token: str = ""
    tme_api_secret: str = ""
    shop_country: str = "DE"
    shop_currency: str = "EUR"
    preferred_shops: list[str] = field(default_factory=list)
    auto_cache_datasheets: bool = False
    datasheet_language_policy: str = "prefer_en"
    price_search_backend: str = "links"
    searxng_url: str = ""
    timeout_seconds: float = 10.0
    datasheet_max_mb: int = 25

    @property
    def digikey_configured(self) -> bool:
        return bool(self.digikey_client_id.strip() and self.digikey_client_secret.strip())

    @property
    def mouser_configured(self) -> bool:
        return bool(self.mouser_api_key.strip())

    @property
    def tme_configured(self) -> bool:
        return bool(self.tme_api_token.strip() and self.tme_api_secret.strip())

    @property
    def language(self) -> str:
        return "de" if self.shop_country in ("DE", "AT", "CH", "LI", "LU") else "en"

    def has(self, name: str) -> bool:
        return bool(str(getattr(self, name, "") or "").strip())

    def masked(self, name: str) -> str:
        return SECRET_MASK if self.has(name) else ""

    def provider_configured(self, provider: str) -> bool:
        if provider == "lcsc":
            return True
        return bool(getattr(self, f"{provider}_configured", False))


async def get_effective_distributor_config(session: AsyncSession) -> EffectiveDistributorConfig:
    from app.services.settings_service import SettingsService

    env = get_settings()
    rows = await SettingsService.get_all_db_rows(session)

    def _val(key: str, env_default: Any) -> Any:
        row = rows.get(key)
        if row is None or row.value_json is None:
            return env_default
        return row.value_json

    cfg = EffectiveDistributorConfig(
        timeout_seconds=float(env.distributor_timeout_seconds),
        datasheet_max_mb=int(env.datasheet_max_mb),
    )
    for attr, (key, env_attr) in SECRET_FIELDS.items():
        setattr(cfg, attr, str(_val(key, getattr(env, env_attr, "")) or "").strip())

    country = str(_val("distributors.shop_country", env.shop_country) or "DE").strip().upper()
    cfg.shop_country = country if _COUNTRY_RE.match(country) else "DE"
    currency = str(_val("distributors.shop_currency", env.shop_currency) or "EUR").strip().upper()
    cfg.shop_currency = currency if _CURRENCY_RE.match(currency) else "EUR"
    cfg.preferred_shops = parse_shop_list(_val("distributors.preferred_shops", env.preferred_shops))
    cfg.auto_cache_datasheets = _truthy(
        _val("distributors.auto_cache_datasheets", env.datasheet_auto_cache)
    )
    policy = str(
        _val("distributors.datasheet_language_policy", env.datasheet_language_policy) or "prefer_en"
    ).strip()
    cfg.datasheet_language_policy = policy if policy in DATASHEET_LANGUAGE_POLICIES else "prefer_en"
    backend = str(_val("distributors.price_search_backend", env.price_search_backend) or "links")
    cfg.price_search_backend = backend if backend in ("links", "searxng") else "links"
    cfg.searxng_url = str(_val("distributors.searxng_url", env.searxng_url) or "").strip().rstrip("/")
    return cfg


async def save_distributor_settings(
    session: AsyncSession,
    *,
    form: dict[str, str],
    user_id: int | None,
) -> EffectiveDistributorConfig:
    """Persist /admin form values. Masked placeholders keep secrets; `clear_<field>` wipes them."""
    from app.services.settings_service import SettingsService

    existing = await get_effective_distributor_config(session)
    updates: dict[str, Any] = {}
    for attr, (key, _env_attr) in SECRET_FIELDS.items():
        if _truthy(form.get(f"clear_{attr}")):
            updates[key] = ""
            continue
        submitted = str(form.get(attr) or "").strip()
        if submitted and submitted != SECRET_MASK:
            updates[key] = submitted

    country = str(form.get("shop_country") or existing.shop_country).strip().upper()
    if not _COUNTRY_RE.match(country):
        raise ValueError("SHOP_COUNTRY must be a 2-letter ISO country code (e.g. DE).")
    currency = str(form.get("shop_currency") or existing.shop_currency).strip().upper()
    if not _CURRENCY_RE.match(currency):
        raise ValueError("SHOP_CURRENCY must be a 3-letter ISO currency code (e.g. EUR).")
    policy = str(form.get("datasheet_language_policy") or existing.datasheet_language_policy).strip()
    if policy not in DATASHEET_LANGUAGE_POLICIES:
        raise ValueError("DATASHEET_LANGUAGE_POLICY must be 'prefer_en' or 'en_only'.")
    backend = str(form.get("price_search_backend") or "links").strip()
    searxng_url = str(form.get("searxng_url") or "").strip().rstrip("/")
    if searxng_url and not re.match(r"^https?://", searxng_url):
        raise ValueError("SearXNG URL must start with http:// or https://.")

    updates.update(
        {
            "distributors.shop_country": country,
            "distributors.shop_currency": currency,
            "distributors.preferred_shops": parse_shop_list(form.get("preferred_shops")),
            "distributors.auto_cache_datasheets": _truthy(form.get("auto_cache_datasheets")),
            "distributors.datasheet_language_policy": policy,
            "distributors.price_search_backend": backend if backend in ("links", "searxng") else "links",
            "distributors.searxng_url": searxng_url,
        }
    )
    await SettingsService.update_many(session, updates, user_id=user_id)
    return await get_effective_distributor_config(session)
