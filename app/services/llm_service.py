from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import AiUsageLog, Category
from app.schemas.llm import (
    DetectedBox,
    ElectronicsAttributes,
    LLMCaptureResult,
    LLMComponentStructuredItem,
    LLMCropCaptureSchema,
    LLMMultiCaptureSchema,
)
from app.services.category_resolver_service import CategoryResolverService
from app.services.footprint_service import get_footprint_service
from app.services.inventory_service import InventoryService
from app.services.settings_service import (
    SECRET_MASK,
    EffectiveLLMConfig,
    SettingsService,
    normalize_llm_base_url,
    resolve_llm_ssl_verify,
)

COMPONENT_CLASS_NAMES: list[str] = [
    "resistor",
    "capacitor",
    "inductor",
    "diode",
    "led",
    "transistor",
    "ic",
    "potentiometer",
    "switch_button",
    "relay",
    "connector",
    "display",
    "board",
    "other",
]

DEFAULT_VISION_PROMPT = (
    "Identify the inventory item(s) in this photo. "
    "MANDATORY STEP 1 (OCR-FIRST): For every component, read and transcribe `ocr_text` FIRST BEFORE deciding `suggested_name` and `mpn`. "
    "For discrete ICs and parts, transcribe all markings completely character-by-character and line-by-line "
    "(separate multi-line chip markings with '\\n', e.g. '2A572M\\nL072CP'; leave empty if unreadable). "
    "For complete development boards or modules ('board'), extract in `ocr_text` ONLY model, manufacturer, chip, and version identifiers "
    "(e.g. 'ESP8266MOD', 'AI-THINKER', 'LoLin') and IGNORE individual GPIO/power pin labels ('D0'-'D8', '3V', 'GND', 'VIN', 'RX', 'TX', 'RST', 'EN'). "
    "MANDATORY STEP 2 (STRICT OCR-TO-MPN & SHORT-CODE MAPPING): Derive `suggested_name` and `mpn` strictly from `ocr_text` "
    "(strip lot/date codes such as '2A572M'). Decode narrow DIP-8/SOIC-8 manufacturer short codes such as Texas Instruments "
    "'L072CP'/'L072' -> 'TL072CP', 'L082CP'/'L082' -> 'TL082CP', 'L062CP'/'L062' -> 'TL062CP'. "
    "NEVER use a generic DIP-8 default like 'NE555' or 'NE555P' when '555' is NOT present in `ocr_text`. "
    "BOARD-LEVEL RULE: If the photo shows a complete development board or assembled PCB module "
    "(e.g. ESP32 DevKit, NodeMCU, Arduino, Raspberry Pi Pico, sensor/breakout module), return the ENTIRE board as a SINGLE "
    "'board' entry and DO NOT list soldered onboard SMD passives, regulators, headers, or bridge chips. "
    "Otherwise, locate every loose discrete component with an individual bounding box per single part "
    "(for parallel or taped axial components, NEVER draw one collective group box across a row; "
    "classify horizontal or vertical axial parts with 4-5 color bands as 'Through-Hole Resistor' / 'resistor' with package 'Axial', NEVER 'inductor'), "
    "count pins carefully for package/footprint, and return the JSON `components` array with `ocr_text` first."
)

DEFAULT_CROP_VISION_PROMPT = (
    "Single cropped electronic component region. "
    "STEP 1: Transcribe `ocr_text` FIRST: for ICs and discrete parts, transcribe all markings completely character-by-character "
    "and line-by-line (preserve line breaks with '\\n', e.g. '2A572M\\nL072CP'; use '' if unreadable); "
    "for complete development boards/modules, include in `ocr_text` ONLY model, manufacturer, chip, and version designations "
    "(e.g. 'ESP8266MOD', 'AI-THINKER', 'LoLin') and IGNORE individual GPIO/power pin labels ('D0'-'D8', '3V', 'GND', 'VIN', 'RX', 'TX', 'RST', 'EN'). "
    "STEP 2: Derive `suggested_name` and `attributes.mpn` STRICTLY from `ocr_text` (strip lot/wafer/date codes like '2A572M'). "
    "Decode narrow DIP-8/SOIC-8 manufacturer short codes (e.g. Texas Instruments 'L072CP'/'L072' -> 'TL072CP', "
    "'L082CP'/'L082' -> 'TL082CP', 'L062CP'/'L062' -> 'TL062CP'). "
    "NEVER guess or default to 'NE555' or 'NE555P' unless '555' literally appears in `ocr_text`. "
    "Classify cylindrical axial parts with 4-5 color stripe bands (horizontal or vertical) as 'Through-Hole Resistor' ('resistor', package 'Axial'), NEVER 'inductor'. "
    "Identify package, pin count, KiCad footprint, manufacturer, and electrical value accurately."
)

FASTENERS_FILL_LEVELS: list[str] = ["FULL", "MEDIUM", "LOW", "EMPTY"]

FASTENERS_VISION_PROMPT = (
    "Identify the workshop fasteners / hardware item(s) or assortment box compartments in this photo (`plugin_type = 'fasteners'`). "
    "CRITICAL RULE 1 (NO PIECE COUNTING): NEVER count individual screws, nuts, or washers inside a compartment or pile "
    "(`quantity` = 1 unless a printed package label explicitly specifies a pack count). "
    "CRITICAL RULE 2 (ASSORTMENT BOX COMPARTMENTS): If the photo shows a multi-compartment assortment box / organizer tray (`Sortimentskasten`), "
    "NEVER return the entire box as 1 single item! Instead, detect EVERY individual compartment (`Fach`) as its own separate entry in `components` "
    "with a tight bounding box (`ymin`, `xmin`, `ymax`, `xmax` in [0.0 - 1.0]) framing that single compartment. "
    "STEP 1: Transcribe any visible compartment/lid/bag label into `ocr_text` first (use '' if unlabeled). "
    "STEP 2: For each compartment or fastener pack, determine hardware type (`Schraube`/`Screw`, `Mutter`/`Nut`, `Unterlegscheibe`/`Washer`, "
    "`Abstandsbolzen`/`Standoff`, `Einschmelzmutter`/`Heat-Set Insert`), estimate `fill_level` (`FULL`, `MEDIUM`, `LOW`, or `EMPTY`), "
    "and extract `thread` (e.g. M3, M4), `length` (e.g. 10 mm, 16 mm, or '' for nuts/washers), `standard` (e.g. DIN 912, DIN 934, DIN 125), "
    "`material` (e.g. Edelstahl A2, Stahl verzinkt, Messing, Nylon), `head_type`, and `drive`."
)

FASTENERS_CROP_VISION_PROMPT = (
    "Single cropped fastener compartment, screw/nut/washer sample, or hardware package label (`plugin_type = 'fasteners'`). "
    "NEVER count individual screws/nuts/washers in the compartment. "
    "STEP 1: Transcribe any printed label or lid chart text in this crop into `ocr_text` first (use '' if unlabeled). "
    "STEP 2: Identify the fastener type (`Schraube`/`Screw`, `Mutter`/`Nut`, `Unterlegscheibe`/`Washer`, `Abstandsbolzen`/`Standoff`, `Einschmelzmutter`/`Heat-Set Insert`), "
    "estimate visual compartment `fill_level` (`FULL`, `MEDIUM`, `LOW`, or `EMPTY`), and extract `attributes` "
    "(`thread`, `length`, `standard`, `material`, `head_type`, `drive`)."
)

FALLBACK_MODELS_BY_PROVIDER: dict[str, list[str]] = {
    "openai_compatible": [
        "qwen2.5-vl-7b-instruct",
        "qwen2.5-14b-instruct",
        "llama3.2-vision:11b",
        "gemma3:12b",
        "smolvlm2-2.2b-instruct",
        "gpt-4o-mini",
        "gpt-4o",
    ],
    "gemini": [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
    ],
    "anthropic": [
        "claude-sonnet-4-20250514",
        "claude-3-7-sonnet-latest",
        "claude-3-5-sonnet-latest",
        "claude-3-5-haiku-latest",
    ],
}


@dataclass
class TokenUsageMetrics:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


_provider_token_usage: ContextVar[TokenUsageMetrics | None] = ContextVar(
    "_provider_token_usage",
    default=None,
)

_crop_inference_mode: ContextVar[bool] = ContextVar(
    "_crop_inference_mode",
    default=False,
)

_custom_schema_override: ContextVar[dict[str, Any] | None] = ContextVar(
    "_custom_schema_override",
    default=None,
)

_verify_ssl_context: ContextVar[bool] = ContextVar(
    "_verify_ssl_context",
    default=True,
)

_self_app_origin: ContextVar[str | None] = ContextVar(
    "_self_app_origin",
    default=None,
)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def is_self_app_origin_url(target_url: str, self_origin: str | None = None) -> bool:
    """Return True if target_url points back to Beaker's own HTTP origin/port."""
    origin = (self_origin or _self_app_origin.get() or "").strip()
    if not origin or not target_url:
        return False
    t = urlsplit(target_url.strip())
    s = urlsplit(origin)
    t_scheme = (t.scheme or "").lower()
    s_scheme = (s.scheme or "").lower()
    if not t_scheme or t_scheme != s_scheme:
        return False
    t_host = (t.hostname or "").lower()
    s_host = (s.hostname or "").lower()
    if not t_host or not s_host:
        return False
    t_port = t.port or (443 if t_scheme == "https" else 80)
    s_port = s.port or (443 if s_scheme == "https" else 80)
    if t_port != s_port:
        return False
    if t_host == s_host:
        return True
    if t_host in _LOOPBACK_HOSTS and s_host in (_LOOPBACK_HOSTS | {"0.0.0.0"}):
        return True
    return False


_TI_SHORT_MPN_RE = re.compile(
    r"^L(0(?:6[124]|7[124]|8[124])(?:C|CP|CD|CDR|CN|IP|ID|IDR|IN|I|P|D|DR|N|AC|ACP|ACD|ACDR|BC|BCP)?|431(?:C|CP|CLP|I|ILP|LP|A|ACLP)?)$",
    re.IGNORECASE,
)
_HALLUCINATED_555_RE = re.compile(r"\b(?:NE|LM|NA|SA|SE|TLC|LMC)?555[A-Z0-9]*\b", re.IGNORECASE)
_CLEAN_OCR_MPN_RE = re.compile(
    r"^(?:ESP32-[A-Z0-9-]+|STM32[A-Z0-9]+|ATMEGA[A-Z0-9]+|TL\d{3}[A-Z0-9]*|LM\d{3,4}[A-Z0-9]*|"
    r"SN74[A-Z0-9]+|CD40\d{2}[A-Z0-9]*|MC14\d{3}[A-Z0-9]*|"
    r"74(?:HC|HCT|LS|AC|ACT|LV|LVC)\d{2,4}[A-Z0-9]*|1N\d{4}[A-Z]*|2N\d{4}[A-Z]*|"
    r"BC\d{3}[A-Z]*|IRF[A-Z0-9]+|LT\d{4}[A-Z0-9]*|OPA\d{3,4}[A-Z0-9]*|MCP\d{3,4}[A-Z0-9]*)$",
    re.IGNORECASE,
)


def _expand_short_ic_mpn(token: str) -> tuple[str | None, str | None]:
    clean_tok = (token or "").strip().strip(",;()[]")
    if not clean_tok:
        return None, None
    m = _TI_SHORT_MPN_RE.match(clean_tok)
    if m:
        return f"TL{m.group(1).upper()}", "Texas Instruments"
    return None, None


def _provider_display_target(provider: str, endpoint: str = "") -> str:
    clean_ep = (endpoint or "").strip()
    if provider == "gemini":
        return "Google Gemini API"
    if provider == "anthropic":
        return "Anthropic Claude API"
    if clean_ep:
        return clean_ep
    return "OpenAI-compatible API"


class LLMProviderRequestError(RuntimeError):
    """Structured LLM provider failure carrying HTTP status or underlying network exception."""

    def __init__(
        self,
        *,
        provider: str,
        endpoint: str = "",
        model: str = "",
        status_code: int | None = None,
        response_snippet: str = "",
        cause: BaseException | None = None,
        reason_code: str = "",
    ) -> None:
        self.provider = provider
        self.endpoint = endpoint
        self.model = model
        self.status_code = status_code
        self.response_snippet = (response_snippet or "").strip()
        self.cause = cause
        self.reason_code = reason_code
        super().__init__(
            describe_llm_provider_error(
                self,
                provider=provider,
                endpoint=endpoint,
                model=model,
                lang="en",
            )
        )


def describe_llm_provider_error(
    exc: BaseException,
    *,
    provider: str = "openai_compatible",
    endpoint: str = "",
    model: str = "",
    lang: Literal["en", "de"] = "en",
) -> str:
    """Translate raw httpx / HTTP / configuration exceptions into clear actionable diagnostics."""
    is_de = lang == "de"
    eff_provider = provider
    eff_endpoint = endpoint
    eff_model = (model or "").strip()
    status_code: int | None = None
    snippet = ""
    reason_code = ""
    root_exc: BaseException = exc

    if isinstance(exc, LLMProviderRequestError):
        eff_provider = exc.provider or eff_provider
        eff_endpoint = exc.endpoint or eff_endpoint
        eff_model = exc.model or eff_model
        status_code = exc.status_code
        snippet = exc.response_snippet
        reason_code = exc.reason_code
        if exc.cause is not None:
            root_exc = exc.cause
    elif isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status_code = exc.response.status_code
        snippet = (exc.response.text or "").strip()[:220]

    target = _provider_display_target(eff_provider, eff_endpoint)
    raw_msg = "" if isinstance(root_exc, LLMProviderRequestError) else str(root_exc).strip()
    low_msg = raw_msg.lower()

    if reason_code == "missing_api_key" or "api key is not configured" in low_msg:
        if is_de:
            return f"Kein API-Key für {target} hinterlegt — bitte unter Einstellungen → KI konfigurieren."
        return f"No API key configured for {target} — please add one in Settings → AI."

    if status_code is None:
        m_http = re.search(r"\bHTTP\s+(\d{3})\b", raw_msg)
        if m_http:
            status_code = int(m_http.group(1))

    if status_code is not None:
        if status_code in (401, 403):
            if is_de:
                return f"Authentifizierung bei {target} fehlgeschlagen (HTTP {status_code} — bitte API-Key in den KI-Einstellungen prüfen)."
            return f"Authentication failed at {target} (HTTP {status_code} — verify your API key in AI settings)."
        if status_code == 404:
            model_hint_de = f" und Modell „{eff_model}“" if eff_model else ""
            model_hint_en = f' and model "{eff_model}"' if eff_model else ""
            if is_de:
                return f"Endpunkt oder Modell bei {target} nicht gefunden (HTTP 404 — bitte Base-URL{model_hint_de} prüfen)."
            return f"Endpoint or model not found at {target} (HTTP 404 — verify Base URL{model_hint_en})."
        if status_code == 429:
            if is_de:
                return f"Anfragelimit oder Kontingent bei {target} erschöpft (HTTP 429 — bitte kurz warten oder Kontingent prüfen)."
            return f"Rate limit or quota exceeded at {target} (HTTP 429 — wait a moment or check provider quota)."
        if status_code >= 500:
            if is_de:
                return f"KI-Server {target} meldet einen Serverfehler (HTTP {status_code} — Modell ggf. nicht geladen oder Dienst überlastet)."
            return f"AI server {target} returned a server error (HTTP {status_code} — model may not be loaded or service is overloaded)."
        detail_tail = f": {snippet[:160]}" if snippet else ""
        if is_de:
            return f"KI-Anfrage an {target} fehlgeschlagen (HTTP {status_code}){detail_tail}"
        return f"AI request to {target} failed (HTTP {status_code}){detail_tail}"

    if isinstance(root_exc, httpx.ConnectTimeout):
        if is_de:
            return f"Keine Antwort von {target} (Verbindungs-Timeout)."
        return f"No response from {target} (connection timed out)."

    if isinstance(root_exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, httpx.TimeoutException)):
        model_note_de = f" ({eff_model})" if eff_model else ""
        model_note_en = f" ({eff_model})" if eff_model else ""
        if is_de:
            return f"Zeitüberschreitung beim Warten auf Antwort von {target}{model_note_de}."
        return f"Timed out waiting for AI response from {target}{model_note_en}."

    is_ip_target = bool(re.search(r"://(?:\d{1,3}\.){3}\d{1,3}(?::|/|$)", target))
    if isinstance(root_exc, httpx.ConnectError):
        if not is_ip_target and (
            "name or service not known" in low_msg
            or "nodename nor servname" in low_msg
            or "getaddrinfo" in low_msg
        ):
            if is_de:
                return f"Hostname von {target} konnte nicht aufgelöst werden."
            return f"Could not resolve hostname for {target}."
        if is_de:
            return f"Verbindung zu {target} abgelehnt — Dienst oder IP/Port prüfen."
        return f"Could not connect to {target} (connection refused or host unreachable)."

    if isinstance(root_exc, httpx.RequestError):
        detail = raw_msg or type(root_exc).__name__
        if is_de:
            return f"Netzwerkfehler bei Anfrage an {target} ({detail})."
        return f"Network error while contacting {target} ({detail})."

    fallback_detail = raw_msg or type(root_exc).__name__
    if fallback_detail.endswith(":"):
        fallback_detail = f"{fallback_detail[:-1].rstrip()} (server unreachable or timed out)"
    if is_de and ("empty or non-json" in low_msg or "empty json" in low_msg or "non-json" in low_msg):
        return f"KI-Anbieter ({target}) lieferte keine gültige strukturierte Antwort — Modell unterstützt ggf. kein Vision/JSON."
    return fallback_detail


def describe_guru_capture_error_en(
    exc: BaseException,
    *,
    provider: str = "openai_compatible",
    endpoint: str = "",
    model: str = "",
) -> str:
    """Format an always-English Amiga Guru Meditation diagnostic line for offline capture fallback."""
    eff_provider = provider
    eff_endpoint = endpoint
    eff_model = (model or "").strip()
    root_exc: BaseException = exc
    status_code: int | None = None

    if isinstance(exc, LLMProviderRequestError):
        eff_provider = exc.provider or eff_provider
        eff_endpoint = exc.endpoint or eff_endpoint
        eff_model = exc.model or eff_model
        status_code = exc.status_code
        if exc.cause is not None:
            root_exc = exc.cause
    elif isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status_code = exc.response.status_code

    target = _provider_display_target(eff_provider, eff_endpoint)
    raw_msg = "" if isinstance(root_exc, LLMProviderRequestError) else str(root_exc).strip()
    low_msg = raw_msg.lower()

    is_ip_target = bool(re.search(r"://(?:\d{1,3}\.){3}\d{1,3}(?::|/|$)", target))
    if status_code is None and isinstance(root_exc, httpx.ConnectError):
        if not is_ip_target and (
            "name or service not known" in low_msg
            or "nodename nor servname" in low_msg
            or "getaddrinfo" in low_msg
        ):
            return (
                f"AI provider unreachable ({target}) — Offline draft active. "
                "Could not resolve hostname; check DNS/network connectivity or Base URL."
            )
        return (
            f"AI provider unreachable ({target}) — Offline draft active. "
            "Check that the AI server is running and verify IP/port."
        )

    if status_code is None and isinstance(root_exc, httpx.ConnectTimeout):
        return (
            f"AI provider unreachable ({target}) — Offline draft active. "
            "Connection timed out; check that the AI server is running and verify IP/port."
        )

    base_en = describe_llm_provider_error(
        exc,
        provider=eff_provider,
        endpoint=eff_endpoint,
        model=eff_model,
        lang="en",
    ).rstrip(".")
    return f"{base_en} — Offline draft active."


@dataclass
class CaptureInferenceOutcome:
    result: LLMCaptureResult
    provider_used: str
    items: list[LLMCaptureResult] = field(default_factory=list)
    detections: list[DetectedBox] = field(default_factory=list)
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    job_id: str | None = None
    used_fallback: bool = False
    warning: str | None = None
    warning_en: str | None = None


@dataclass
class LLMConnectionTestOutcome:
    ok: bool
    provider: str
    model: str
    latency_ms: int
    message: str
    sample_name: str | None = None
    message_en: str | None = None


@dataclass
class ProviderModelsOutcome:
    provider: Literal["openai_compatible", "gemini", "anthropic"]
    models: list[str]
    selected_model: str
    source: Literal["live", "fallback"]
    message: str | None = None


def _extract_json_data(raw_text: str) -> Any:
    if not raw_text or not str(raw_text).strip():
        return {}
    clean = str(raw_text).strip()
    if "```" in clean:
        fence = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", clean)
        if fence:
            clean = fence.group(1).strip()
    try:
        return json.loads(clean)
    except Exception:
        pass
    b_idx = clean.find("{")
    k_idx = clean.find("[")
    idx = -1
    if b_idx != -1 and k_idx != -1:
        idx = min(b_idx, k_idx)
    elif b_idx != -1:
        idx = b_idx
    elif k_idx != -1:
        idx = k_idx
    if idx != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(clean[idx:])
            return obj if isinstance(obj, (dict, list)) else {}
        except Exception:
            pass
    return {}


def _build_gemini_multi_schema() -> dict[str, Any]:
    """Strictly typed Gemini OpenAPI schema (`ocr_text` first for OCR-before-MPN chain-of-thought)."""
    return {
        "type": "OBJECT",
        "properties": {
            "components": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "ocr_text": {
                            "type": "STRING",
                            "description": (
                                "STEP 1: Full line-by-line transcription of IC/component markings (separate lines with \\n); "
                                "for dev boards/modules, only model/manufacturer/chip/version (e.g. ESP8266MOD, AI-THINKER, LoLin), "
                                "ignoring GPIO/power pin labels (D0-D8, 3V, GND, VIN, RX, TX, RST, EN)"
                            ),
                        },
                        "component_class": {
                            "type": "STRING",
                            "enum": COMPONENT_CLASS_NAMES,
                            "description": "Broad electronic component class",
                        },
                        "suggested_name": {
                            "type": "STRING",
                            "description": "Concise part name strictly derived from ocr_text (e.g. 'TL072CP Dual JFET Op-Amp', 'CD4011BE Quad NAND', '4.7kΩ 0805')",
                        },
                        "description": {
                            "type": "STRING",
                            "description": "Localized short technical description",
                        },
                        "category_slug": {
                            "type": "STRING",
                            "description": "Canonical language-neutral category slug from EXISTING_CATEGORIES (e.g. 'electronics.passives.resistors')",
                        },
                        "category_path": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                            "description": "Category hierarchy path segments",
                        },
                        "suggested_category_en": {
                            "type": "STRING",
                            "description": "English leaf label when proposing a new category",
                        },
                        "suggested_category_de": {
                            "type": "STRING",
                            "description": "German leaf label when proposing a new category",
                        },
                        "mpn": {"type": "STRING", "description": "Clean Manufacturer Part Number derived from ocr_text without lot code"},
                        "manufacturer": {"type": "STRING", "description": "Manufacturer name"},
                        "package": {
                            "type": "STRING",
                            "description": "Physical package (e.g. DIP-14, DIP-8, SOIC-8, TO-220, 0805)",
                        },
                        "footprint": {
                            "type": "STRING",
                            "description": "KiCad Library:Footprint identifier if known",
                        },
                        "value": {"type": "STRING", "description": "Electrical value (e.g. 4.7kΩ ±5%, 100nF)"},
                        "voltage": {"type": "STRING", "description": "Voltage rating (e.g. 3.3V, 50V)"},
                        "ic_subgroup": {
                            "type": "STRING",
                            "description": "For ICs: analog, logic, mcu, special, or empty",
                        },
                        "quantity": {
                            "type": "INTEGER",
                            "description": "1 per boxed component in photos, or parsed quantity from text",
                        },
                        "ymin": {"type": "NUMBER", "description": "Normalized top edge [0.0 - 1.0]"},
                        "xmin": {"type": "NUMBER", "description": "Normalized left edge [0.0 - 1.0]"},
                        "ymax": {"type": "NUMBER", "description": "Normalized bottom edge [0.0 - 1.0]"},
                        "xmax": {"type": "NUMBER", "description": "Normalized right edge [0.0 - 1.0]"},
                        "confidence": {"type": "NUMBER", "description": "Confidence score [0.0 - 1.0]"},
                    },
                    "required": [
                        "ocr_text",
                        "component_class",
                        "suggested_name",
                        "category_path",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                        "confidence",
                    ],
                },
            }
        },
        "required": ["components"],
    }


def _build_gemini_crop_schema() -> dict[str, Any]:
    """Strictly typed Gemini OpenAPI schema for single-crop re-analysis (`ocr_text` first)."""
    return {
        "type": "OBJECT",
        "properties": {
            "ocr_text": {
                "type": "STRING",
                "description": (
                    "STEP 1: Full line-by-line transcription of IC/component markings (separate lines with \\n); "
                    "for dev boards/modules, only model/manufacturer/chip/version (e.g. ESP8266MOD, AI-THINKER, LoLin), "
                    "ignoring GPIO/power pin labels (D0-D8, 3V, GND, VIN, RX, TX, RST, EN)"
                ),
            },
            "suggested_name": {
                "type": "STRING",
                "description": "Concise part name strictly derived from ocr_text (never NE555 unless 555 is in ocr_text)",
            },
            "description": {
                "type": "STRING",
                "description": "Localized short technical description",
            },
            "category_path": {
                "type": "ARRAY",
                "items": {"type": "STRING"},
                "description": "Category hierarchy path segments",
            },
            "attributes": {
                "type": "OBJECT",
                "properties": {
                    "component_class": {
                        "type": "STRING",
                        "enum": COMPONENT_CLASS_NAMES,
                    },
                    "mpn": {
                        "type": "STRING",
                        "description": "Clean Manufacturer Part Number derived from ocr_text (decode short codes e.g. L072CP -> TL072CP)",
                    },
                    "manufacturer": {"type": "STRING"},
                    "package": {"type": "STRING"},
                    "footprint": {"type": "STRING"},
                    "value": {"type": "STRING"},
                    "voltage": {"type": "STRING"},
                    "ic_subgroup": {"type": "STRING"},
                },
                "required": ["component_class", "mpn", "package"],
            },
            "category_slug": {
                "type": "STRING",
                "description": "Canonical language-neutral category slug from EXISTING_CATEGORIES",
            },
            "suggested_category_en": {"type": "STRING"},
            "suggested_category_de": {"type": "STRING"},
            "confidence": {"type": "NUMBER", "description": "Confidence score [0.0 - 1.0]"},
        },
        "required": [
            "ocr_text",
            "suggested_name",
            "description",
            "category_path",
            "attributes",
            "confidence",
        ],
    }


def _build_openai_multi_schema() -> dict[str, Any]:
    """Strictly typed JSON Schema for OpenAI-compatible servers (`ocr_text` first)."""
    return {
        "type": "object",
        "properties": {
            "components": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ocr_text": {"type": ["string", "null"]},
                        "component_class": {"type": "string", "enum": COMPONENT_CLASS_NAMES},
                        "suggested_name": {"type": "string"},
                        "description": {"type": "string"},
                        "category_slug": {"type": ["string", "null"]},
                        "category_path": {"type": "array", "items": {"type": "string"}},
                        "suggested_category_en": {"type": ["string", "null"]},
                        "suggested_category_de": {"type": ["string", "null"]},
                        "mpn": {"type": ["string", "null"]},
                        "manufacturer": {"type": ["string", "null"]},
                        "package": {"type": ["string", "null"]},
                        "footprint": {"type": ["string", "null"]},
                        "value": {"type": ["string", "null"]},
                        "voltage": {"type": ["string", "null"]},
                        "ic_subgroup": {"type": ["string", "null"]},
                        "quantity": {"type": "integer"},
                        "ymin": {"type": "number"},
                        "xmin": {"type": "number"},
                        "ymax": {"type": "number"},
                        "xmax": {"type": "number"},
                        "confidence": {"type": "number"},
                    },
                    "required": ["ocr_text", "suggested_name", "category_path", "ymin", "xmin", "ymax", "xmax"],
                },
            }
        },
        "required": ["components"],
    }


def _build_openai_crop_schema() -> dict[str, Any]:
    """Strictly typed JSON Schema for single-crop re-analysis (`ocr_text` first)."""
    return {
        "type": "object",
        "properties": {
            "ocr_text": {"type": "string"},
            "suggested_name": {"type": "string"},
            "description": {"type": "string"},
            "category_path": {"type": "array", "items": {"type": "string"}},
            "attributes": {
                "type": "object",
                "properties": {
                    "component_class": {"type": "string", "enum": COMPONENT_CLASS_NAMES},
                    "mpn": {"type": ["string", "null"]},
                    "manufacturer": {"type": ["string", "null"]},
                    "package": {"type": ["string", "null"]},
                    "footprint": {"type": ["string", "null"]},
                    "value": {"type": ["string", "null"]},
                    "voltage": {"type": ["string", "null"]},
                    "ic_subgroup": {"type": ["string", "null"]},
                },
                "required": ["component_class", "mpn", "package"],
            },
            "category_slug": {"type": ["string", "null"]},
            "suggested_category_en": {"type": ["string", "null"]},
            "suggested_category_de": {"type": ["string", "null"]},
            "confidence": {"type": "number"},
        },
        "required": ["ocr_text", "suggested_name", "description", "category_path", "attributes", "confidence"],
    }


def _attr_to_gemini_prop(attr: Any) -> dict[str, Any]:
    """Map a PluginAttributeDef to a Gemini OpenAPI schema property."""
    atype = (getattr(attr, "attr_type", "string") or "string").strip().lower()
    desc_parts: list[str] = []
    if atype == "rating":
        max_r = getattr(attr, "max_rating", 5) or 5
        desc_parts.append(f"Integer rating from 1 to {max_r}")
    elif atype == "color":
        desc_parts.append("Hex color code (e.g. #RRGGBB)")
    elif atype == "date":
        desc_parts.append("ISO-8601 date (YYYY-MM-DD)")
    if getattr(attr, "unit", ""):
        desc_parts.append(f"Unit: {attr.unit}")
    if getattr(attr, "example", ""):
        desc_parts.append(f"Example: {attr.example}")
    desc = "; ".join(desc_parts)

    if atype in ("number", "float", "integer", "int", "rating"):
        prop: dict[str, Any] = {"type": "INTEGER" if atype in ("integer", "int", "rating") else "NUMBER"}
    elif atype in ("boolean", "bool"):
        prop = {"type": "BOOLEAN"}
    elif atype in ("enum", "svg_badge") and getattr(attr, "options", ()):
        prop = {"type": "STRING", "enum": list(attr.options)}
    else:
        prop = {"type": "STRING"}
    if desc:
        prop["description"] = desc
    return prop


def _attr_to_openai_prop(attr: Any) -> dict[str, Any]:
    """Map a PluginAttributeDef to an OpenAI JSON Schema property."""
    atype = (getattr(attr, "attr_type", "string") or "string").strip().lower()
    desc_parts: list[str] = []
    if atype == "rating":
        max_r = getattr(attr, "max_rating", 5) or 5
        desc_parts.append(f"Integer rating from 1 to {max_r}")
    elif atype == "color":
        desc_parts.append("Hex color code (e.g. #RRGGBB)")
    elif atype == "date":
        desc_parts.append("ISO-8601 date (YYYY-MM-DD)")
    if getattr(attr, "unit", ""):
        desc_parts.append(f"Unit: {attr.unit}")
    if getattr(attr, "example", ""):
        desc_parts.append(f"Example: {attr.example}")
    desc = "; ".join(desc_parts)

    if atype in ("integer", "int", "rating"):
        prop: dict[str, Any] = {"type": ["integer", "null"]}
    elif atype in ("number", "float"):
        prop = {"type": ["number", "null"]}
    elif atype in ("boolean", "bool"):
        prop = {"type": ["boolean", "null"]}
    elif atype in ("enum", "svg_badge") and getattr(attr, "options", ()):
        prop = {"type": ["string", "null"], "enum": list(attr.options) + [None]}
    else:
        prop = {"type": ["string", "null"]}
    if desc:
        prop["description"] = desc
    return prop


def _build_generic_plugin_gemini_schema(plugin: Any, *, is_crop: bool = False) -> dict[str, Any]:
    """Build a Gemini OpenAPI schema dynamically from a custom plugin's manifest attributes."""
    item_props: dict[str, Any] = {
        "ocr_text": {"type": "STRING"},
        "suggested_name": {"type": "STRING"},
        "description": {"type": "STRING"},
        "category_slug": {"type": "STRING"},
        "category_path": {"type": "ARRAY", "items": {"type": "STRING"}},
        "suggested_category_en": {"type": "STRING"},
        "suggested_category_de": {"type": "STRING"},
        "quantity": {"type": "INTEGER"},
        "confidence": {"type": "NUMBER"},
    }
    for attr in getattr(plugin, "attributes", ()):
        item_props[attr.key] = _attr_to_gemini_prop(attr)

    if is_crop:
        return {
            "type": "OBJECT",
            "properties": item_props,
            "required": ["ocr_text", "suggested_name", "category_path", "confidence"],
        }

    item_props.update(
        {
            "ymin": {"type": "NUMBER"},
            "xmin": {"type": "NUMBER"},
            "ymax": {"type": "NUMBER"},
            "xmax": {"type": "NUMBER"},
        }
    )
    return {
        "type": "OBJECT",
        "properties": {
            "components": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": item_props,
                    "required": [
                        "ocr_text",
                        "suggested_name",
                        "category_path",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                        "confidence",
                    ],
                },
            }
        },
        "required": ["components"],
    }


def _build_generic_plugin_openai_schema(plugin: Any, *, is_crop: bool = False) -> dict[str, Any]:
    """Build an OpenAI-compatible JSON Schema dynamically from a custom plugin's manifest attributes."""
    item_props: dict[str, Any] = {
        "ocr_text": {"type": ["string", "null"]},
        "suggested_name": {"type": "string"},
        "description": {"type": "string"},
        "category_slug": {"type": ["string", "null"]},
        "category_path": {"type": "array", "items": {"type": "string"}},
        "suggested_category_en": {"type": ["string", "null"]},
        "suggested_category_de": {"type": ["string", "null"]},
        "quantity": {"type": "integer"},
        "confidence": {"type": "number"},
    }
    for attr in getattr(plugin, "attributes", ()):
        item_props[attr.key] = _attr_to_openai_prop(attr)

    if is_crop:
        return {
            "type": "object",
            "properties": item_props,
            "required": ["ocr_text", "suggested_name", "category_path"],
        }

    item_props.update(
        {
            "ymin": {"type": "number"},
            "xmin": {"type": "number"},
            "ymax": {"type": "number"},
            "xmax": {"type": "number"},
        }
    )
    return {
        "type": "object",
        "properties": {
            "components": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": item_props,
                    "required": [
                        "ocr_text",
                        "suggested_name",
                        "category_path",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                    ],
                },
            }
        },
        "required": ["components"],
    }


def _build_fasteners_gemini_multi_schema() -> dict[str, Any]:
    """Strictly typed Gemini OpenAPI schema for Fasteners & Assortment Box compartment capture."""
    return {
        "type": "OBJECT",
        "properties": {
            "components": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "ocr_text": {
                            "type": "STRING",
                            "description": "Printed compartment/lid/package label transcription, or empty string if unlabeled",
                        },
                        "suggested_name": {
                            "type": "STRING",
                            "description": "Concise fastener designation (e.g. 'Zylinderschraube DIN 912 M4x16 Edelstahl A2' or 'M4x16 Socket Cap Screw DIN 912 A2')",
                        },
                        "description": {
                            "type": "STRING",
                            "description": "Short hardware summary without counting loose pieces",
                        },
                        "category_slug": {
                            "type": "STRING",
                            "description": "Fasteners category slug (e.g. 'fasteners.screws_bolts.machine', 'fasteners.nuts', 'fasteners.washers')",
                        },
                        "category_path": {
                            "type": "ARRAY",
                            "items": {"type": "STRING"},
                        },
                        "suggested_category_en": {"type": "STRING"},
                        "suggested_category_de": {"type": "STRING"},
                        "fill_level": {
                            "type": "STRING",
                            "enum": FASTENERS_FILL_LEVELS,
                            "description": "Visual compartment fill level: FULL, MEDIUM, LOW, or EMPTY",
                        },
                        "thread": {"type": "STRING", "description": "Thread size, e.g. M3, M4, M5"},
                        "length": {"type": "STRING", "description": "Nominal length in mm, e.g. 10 mm, 16 mm (empty for nuts/washers)"},
                        "standard": {"type": "STRING", "description": "Norm / standard, e.g. DIN 912, DIN 934, DIN 125, ISO 7380"},
                        "material": {"type": "STRING", "description": "Material / finish, e.g. Edelstahl A2, Stahl verzinkt, Messing, Nylon"},
                        "head_type": {"type": "STRING", "description": "Head / part form, e.g. Zylinderkopf, Senkkopf, Linsenkopf, Sechskant, Mutter, Unterlegscheibe"},
                        "drive": {"type": "STRING", "description": "Drive type, e.g. Innensechskant, Torx, Kreuzschlitz PH/PZ, Schlitz, Ohne"},
                        "quantity": {
                            "type": "INTEGER",
                            "description": "Keep 1 for compartment fill-level tracking (never count individual screws)",
                        },
                        "ymin": {"type": "NUMBER"},
                        "xmin": {"type": "NUMBER"},
                        "ymax": {"type": "NUMBER"},
                        "xmax": {"type": "NUMBER"},
                        "confidence": {"type": "NUMBER"},
                    },
                    "required": [
                        "ocr_text",
                        "suggested_name",
                        "category_path",
                        "fill_level",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                        "confidence",
                    ],
                },
            }
        },
        "required": ["components"],
    }


def _build_fasteners_gemini_crop_schema() -> dict[str, Any]:
    """Strictly typed Gemini OpenAPI schema for single cropped fastener compartment or label."""
    return {
        "type": "OBJECT",
        "properties": {
            "ocr_text": {"type": "STRING"},
            "suggested_name": {"type": "STRING"},
            "description": {"type": "STRING"},
            "category_path": {"type": "ARRAY", "items": {"type": "STRING"}},
            "fill_level": {"type": "STRING", "enum": FASTENERS_FILL_LEVELS},
            "attributes": {
                "type": "OBJECT",
                "properties": {
                    "thread": {"type": "STRING"},
                    "length": {"type": "STRING"},
                    "standard": {"type": "STRING"},
                    "material": {"type": "STRING"},
                    "head_type": {"type": "STRING"},
                    "drive": {"type": "STRING"},
                },
                "required": ["thread", "head_type", "drive"],
            },
            "category_slug": {"type": "STRING"},
            "suggested_category_en": {"type": "STRING"},
            "suggested_category_de": {"type": "STRING"},
            "confidence": {"type": "NUMBER"},
        },
        "required": [
            "ocr_text",
            "suggested_name",
            "description",
            "category_path",
            "fill_level",
            "attributes",
            "confidence",
        ],
    }


def _build_fasteners_openai_multi_schema() -> dict[str, Any]:
    """Strictly typed JSON Schema for OpenAI-compatible servers in Fasteners / Assortment Box mode."""
    return {
        "type": "object",
        "properties": {
            "components": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ocr_text": {"type": ["string", "null"]},
                        "suggested_name": {"type": "string"},
                        "description": {"type": "string"},
                        "category_slug": {"type": ["string", "null"]},
                        "category_path": {"type": "array", "items": {"type": "string"}},
                        "suggested_category_en": {"type": ["string", "null"]},
                        "suggested_category_de": {"type": ["string", "null"]},
                        "fill_level": {"type": "string", "enum": FASTENERS_FILL_LEVELS},
                        "thread": {"type": ["string", "null"]},
                        "length": {"type": ["string", "null"]},
                        "standard": {"type": ["string", "null"]},
                        "material": {"type": ["string", "null"]},
                        "head_type": {"type": ["string", "null"]},
                        "drive": {"type": ["string", "null"]},
                        "quantity": {"type": "integer"},
                        "ymin": {"type": "number"},
                        "xmin": {"type": "number"},
                        "ymax": {"type": "number"},
                        "xmax": {"type": "number"},
                        "confidence": {"type": "number"},
                    },
                    "required": [
                        "ocr_text",
                        "suggested_name",
                        "category_path",
                        "fill_level",
                        "ymin",
                        "xmin",
                        "ymax",
                        "xmax",
                    ],
                },
            }
        },
        "required": ["components"],
    }


def _build_fasteners_openai_crop_schema() -> dict[str, Any]:
    """Strictly typed JSON Schema for OpenAI-compatible single fastener compartment/label crop."""
    return {
        "type": "object",
        "properties": {
            "ocr_text": {"type": "string"},
            "suggested_name": {"type": "string"},
            "description": {"type": "string"},
            "category_path": {"type": "array", "items": {"type": "string"}},
            "fill_level": {"type": "string", "enum": FASTENERS_FILL_LEVELS},
            "attributes": {
                "type": "object",
                "properties": {
                    "thread": {"type": ["string", "null"]},
                    "length": {"type": ["string", "null"]},
                    "standard": {"type": ["string", "null"]},
                    "material": {"type": ["string", "null"]},
                    "head_type": {"type": ["string", "null"]},
                    "drive": {"type": ["string", "null"]},
                },
                "required": ["thread", "head_type", "drive"],
            },
            "category_slug": {"type": ["string", "null"]},
            "suggested_category_en": {"type": ["string", "null"]},
            "suggested_category_de": {"type": ["string", "null"]},
            "confidence": {"type": "number"},
        },
        "required": [
            "ocr_text",
            "suggested_name",
            "description",
            "category_path",
            "fill_level",
            "attributes",
            "confidence",
        ],
    }


def _normalize_fill_level(raw_val: Any, default: str | None = None) -> str | None:
    s = str(raw_val or "").strip().upper()
    if s in ("FULL", "VOLL", "100%"):
        return "FULL"
    if s in ("MEDIUM", "MED", "HALF", "HALB", "MITTEL", "50%"):
        return "MEDIUM"
    if s in ("LOW", "NIEDRIG", "WENIG", "SPARSE"):
        return "LOW"
    if s in ("EMPTY", "LEER", "NONE", "0%"):
        return "EMPTY"
    return default


_FASTENER_HINT_RE = re.compile(
    r"\b(?:DIN\s*\d{2,5}|ISO\s*\d{3,5}|M(?:1\.6|2|2\.5|3|4|5|6|8|10|12)\s*[x×*]\s*\d+|"
    r"schraub\w*|zylinderkopf\w*|senkkopf\w*|linsenkopf\w*|madenschraub\w*|sechskantmutter\w*|"
    r"unterlegscheib\w*|einschmelzmutter\w*|sortimentskasten|edelstahl\s*a[24]|innensechskant|"
    r"inbus|torx\s*t\d+|socket\s*cap|countersunk|hex\s*nut|heat[-\s]*set\s*insert|fastener\w*)\b",
    re.IGNORECASE,
)
_ELECTRONICS_HINT_RE = re.compile(
    r"\b(?:dip-\d+|soic-\d+|sot-\d+|qfp-\d+|qfn-\d+|0402|0603|0805|1206|kohm|mohm|µf|uf|nf|pf|"
    r"esp32|stm32|atmega|ne555|tl0[678]\d|lm\d{3}|mosfet|op-?amp|resistor|widerstand|capacitor|kondensator)\b",
    re.IGNORECASE,
)


def _looks_like_fasteners_text(text: str) -> bool:
    clean = (text or "").strip()
    if not clean:
        return False
    if _ELECTRONICS_HINT_RE.search(clean):
        return False
    return bool(_FASTENER_HINT_RE.search(clean))


def _parse_normalized_box(raw_comp: dict[str, Any]) -> tuple[float, float, float, float] | None:
    b2d = raw_comp.get("box_2d") or raw_comp.get("bbox") or raw_comp.get("box")
    try:
        if isinstance(b2d, (list, tuple)) and len(b2d) == 4:
            y1, x1, y2, x2 = [float(v) for v in b2d]
        else:
            if all(raw_comp.get(k) is None for k in ("ymin", "xmin", "ymax", "xmax")):
                return None
            y1 = float(raw_comp.get("ymin") or 0.0)
            x1 = float(raw_comp.get("xmin") or 0.0)
            y2 = float(raw_comp.get("ymax") or 0.0)
            x2 = float(raw_comp.get("xmax") or 0.0)

        if y1 > 1.0 or x1 > 1.0 or y2 > 1.0 or x2 > 1.0:
            y1, x1, y2, x2 = y1 / 1000.0, x1 / 1000.0, y2 / 1000.0, x2 / 1000.0

        ymin, ymax = max(0.0, min(1.0, min(y1, y2))), max(0.0, min(1.0, max(y1, y2)))
        xmin, xmax = max(0.0, min(1.0, min(x1, x2))), max(0.0, min(1.0, max(x1, x2)))
        if (ymax - ymin) <= 0.005 or (xmax - xmin) <= 0.005:
            return None
        return (round(ymin, 4), round(xmin, 4), round(ymax, 4), round(xmax, 4))
    except Exception:
        return None


def _candidate_local_urls(configured_url: str, *, self_origin: str | None = None) -> list[str]:
    clean = normalize_llm_base_url(configured_url, fallback="http://localhost:1234/v1")
    candidates = [clean]
    in_docker = Path("/.dockerenv").exists()
    if "127.0.0.1" in clean:
        candidates.append(clean.replace("127.0.0.1", "localhost"))
        if in_docker:
            candidates.append(clean.replace("127.0.0.1", "host.docker.internal"))
    elif "localhost" in clean:
        candidates.append(clean.replace("localhost", "127.0.0.1"))
        if in_docker:
            candidates.append(clean.replace("localhost", "host.docker.internal"))
    elif "host.docker.internal" in clean:
        candidates.append(clean.replace("host.docker.internal", "127.0.0.1"))
        candidates.append(clean.replace("host.docker.internal", "localhost"))
    deduped = list(dict.fromkeys(candidates))
    return [c for c in deduped if not is_self_app_origin_url(c, self_origin)]


class LLMService:
    """Dual-mode Multimodal Multi-Component Vision-LLM & Text-LLM service."""

    @classmethod
    def build_capture_schema(
        cls,
        domain: str,
        *,
        provider: str = "openai",
        is_crop: bool = False,
    ) -> dict[str, Any]:
        """Return the structured JSON schema for a built-in or custom domain plugin."""
        from app.services.plugin_service import get_plugin_loader_service

        eff_domain = (domain or "electronics").strip().lower() or "electronics"
        prov = (provider or "openai").strip().lower()
        if eff_domain == "fasteners":
            if prov == "gemini":
                return _build_fasteners_gemini_crop_schema() if is_crop else _build_fasteners_gemini_multi_schema()
            return _build_fasteners_openai_crop_schema() if is_crop else _build_fasteners_openai_multi_schema()
        if eff_domain not in ("electronics", "filament", "literature"):
            plugin = get_plugin_loader_service().get_plugin(eff_domain)
            if plugin is not None:
                if prov == "gemini":
                    return _build_generic_plugin_gemini_schema(plugin, is_crop=is_crop)
                return _build_generic_plugin_openai_schema(plugin, is_crop=is_crop)
        if prov == "gemini":
            return _build_gemini_crop_schema() if is_crop else _build_gemini_multi_schema()
        return _build_openai_crop_schema() if is_crop else _build_openai_multi_schema()

    @classmethod
    def _build_system_prompt(
        cls,
        target_language: Literal["en", "de"],
        existing_paths: list[list[str]],
        *,
        is_crop: bool = False,
        category_index_lines: list[str] | None = None,
        plugin_type: str = "electronics",
    ) -> str:
        from app.services.plugin_service import get_plugin_loader_service

        eff_domain = (plugin_type or "electronics").strip().lower() or "electronics"
        plugin_obj = get_plugin_loader_service().get_plugin(eff_domain)
        plugin_prompt = get_plugin_loader_service().load_prompt_template(eff_domain)
        is_builtin = eff_domain in ("electronics", "fasteners", "filament", "literature")
        if not plugin_prompt and is_builtin and eff_domain != "electronics":
            plugin_prompt = get_plugin_loader_service().load_prompt_template("electronics")
        if plugin_prompt:
            template = plugin_prompt
        else:
            disp = plugin_obj.display_name if plugin_obj else eff_domain.title()
            template = (
                f"You are an expert inventory assistant for the '{disp}' domain.\n"
                f"Extract structured metadata as JSON in {{language_label}}.\n"
                f"Existing categories:\n{{existing_categories}}"
            )
        language_label = "German (Deutsch)" if target_language == "de" else "English"
        if category_index_lines:
            formatted_paths = "\n".join(category_index_lines)
        else:
            formatted_paths = (
                "\n".join(f"- {' > '.join(p)}" for p in existing_paths)
                if existing_paths
                else "- (None yet)"
            )
        if not is_builtin and plugin_obj is not None:
            rendered = (
                template.replace("{target_language}", target_language)
                .replace("{language_label}", language_label)
                .replace("{existing_categories}", formatted_paths)
            )
            attr_example = {
                a.key: (a.example or f"<{a.attr_type}>")
                for a in plugin_obj.attributes
            }
            sample_obj: dict[str, Any] = {
                "ocr_text": "",
                "suggested_name": f"{plugin_obj.display_name} Item",
                "description": "",
                "category_path": [plugin_obj.display_name],
                "suggested_category_en": plugin_obj.display_name,
                "suggested_category_de": plugin_obj.display_name,
                "quantity": 1,
                **attr_example,
                "confidence": 0.9,
            }
            if not is_crop:
                sample_obj.update({"ymin": 0.1, "xmin": 0.1, "ymax": 0.8, "xmax": 0.8})
                payload_hint = {"components": [sample_obj]}
            else:
                payload_hint = sample_obj
            return (
                rendered
                + "\n\nReturn strictly valid JSON matching this structure:\n"
                + json.dumps(payload_hint, ensure_ascii=False, indent=2)
            )
        if eff_domain == "fasteners":
            if is_crop:
                fastener_crop_example = {
                    "ocr_text": "DIN 912 M4x16 A2",
                    "suggested_name": (
                        "Zylinderschraube DIN 912 M4x16 Edelstahl A2"
                        if target_language == "de"
                        else "M4x16 Socket Cap Screw DIN 912 A2"
                    ),
                    "description": (
                        "Zylinderschraube mit Innensechskant, Edelstahl A2"
                        if target_language == "de"
                        else "Hex socket head cap screw, A2 stainless steel"
                    ),
                    "category_path": (
                        ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen", "Maschinenschrauben"]
                        if target_language == "de"
                        else ["Fasteners & Hardware", "Screws & Bolts", "Machine Screws"]
                    ),
                    "fill_level": "MEDIUM",
                    "attributes": {
                        "thread": "M4",
                        "length": "16 mm",
                        "standard": "DIN 912",
                        "material": "Edelstahl A2" if target_language == "de" else "A2 Stainless",
                        "head_type": "Zylinderkopf" if target_language == "de" else "Socket Cap",
                        "drive": "Innensechskant" if target_language == "de" else "Hex / Allen",
                    },
                    "category_slug": "fasteners.screws_bolts.machine",
                    "suggested_category_en": "Machine Screws",
                    "suggested_category_de": "Maschinenschrauben",
                    "confidence": 0.94,
                }
                return (
                    template.format(
                        target_language=target_language,
                        language_label=language_label,
                        existing_categories=formatted_paths,
                    )
                    + "\n\nSingle-Crop Fastener Compartment Mode: Output strictly one JSON object for the cropped compartment/fastener (NEVER count individual screws; estimate `fill_level`):\n"
                    + json.dumps(fastener_crop_example, ensure_ascii=False, indent=2)
                )

            fastener_multi_example = [
                {
                    "ocr_text": "M4x10",
                    "suggested_name": (
                        "Zylinderschraube DIN 912 M4x10 Edelstahl A2"
                        if target_language == "de"
                        else "M4x10 Socket Cap Screw DIN 912 A2"
                    ),
                    "description": (
                        "Fach mit M4x10 Innensechskant-Zylinderschrauben"
                        if target_language == "de"
                        else "Compartment with M4x10 hex socket cap screws"
                    ),
                    "category_slug": "fasteners.screws_bolts.machine",
                    "category_path": (
                        ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen", "Maschinenschrauben"]
                        if target_language == "de"
                        else ["Fasteners & Hardware", "Screws & Bolts", "Machine Screws"]
                    ),
                    "suggested_category_en": "Machine Screws",
                    "suggested_category_de": "Maschinenschrauben",
                    "fill_level": "FULL",
                    "thread": "M4",
                    "length": "10 mm",
                    "standard": "DIN 912",
                    "material": "Edelstahl A2" if target_language == "de" else "A2 Stainless",
                    "head_type": "Zylinderkopf" if target_language == "de" else "Socket Cap",
                    "drive": "Innensechskant" if target_language == "de" else "Hex / Allen",
                    "quantity": 1,
                    "ymin": 0.08,
                    "xmin": 0.05,
                    "ymax": 0.48,
                    "xmax": 0.34,
                    "confidence": 0.93,
                },
                {
                    "ocr_text": "M4",
                    "suggested_name": (
                        "Sechskantmutter DIN 934 M4 Edelstahl A2"
                        if target_language == "de"
                        else "M4 Hex Nut DIN 934 A2"
                    ),
                    "description": (
                        "Fach mit M4 Sechskantmuttern"
                        if target_language == "de"
                        else "Compartment with M4 hex nuts"
                    ),
                    "category_slug": "fasteners.nuts",
                    "category_path": (
                        ["Eisenwaren & Verbindungselemente", "Muttern"]
                        if target_language == "de"
                        else ["Fasteners & Hardware", "Nuts"]
                    ),
                    "suggested_category_en": "Nuts",
                    "suggested_category_de": "Muttern",
                    "fill_level": "MEDIUM",
                    "thread": "M4",
                    "length": "",
                    "standard": "DIN 934",
                    "material": "Edelstahl A2" if target_language == "de" else "A2 Stainless",
                    "head_type": "Mutter" if target_language == "de" else "Nut",
                    "drive": "Außensechskant" if target_language == "de" else "External Hex",
                    "quantity": 1,
                    "ymin": 0.52,
                    "xmin": 0.05,
                    "ymax": 0.92,
                    "xmax": 0.34,
                    "confidence": 0.92,
                },
            ]
            return (
                template.format(
                    target_language=target_language,
                    language_label=language_label,
                    existing_categories=formatted_paths,
                )
                + "\n\nExample JSON format (one entry per compartment bounding box, NEVER 1 box for the whole tray and NEVER count loose screws):\n"
                + json.dumps({"components": fastener_multi_example}, ensure_ascii=False, indent=2)
            )
        if is_crop:
            crop_example = {
                "ocr_text": "2A572M\nL072CP",
                "suggested_name": "TL072CP",
                "description": (
                    "Rauscharmer zweifacher JFET-Operationsverstärker, DIP-8"
                    if target_language == "de"
                    else "Low-Noise Dual JFET-Input Operational Amplifier, DIP-8"
                ),
                "category_path": (
                    ["Elektronik", "Integrierte Schaltkreise", "Analog-ICs"]
                    if target_language == "de"
                    else ["Electronics", "Integrated Circuits", "Analog ICs"]
                ),
                "attributes": {
                    "component_class": "ic",
                    "mpn": "TL072CP",
                    "manufacturer": "Texas Instruments",
                    "package": "DIP-8",
                    "footprint": "Package_DIP:DIP-8_W7.62mm",
                    "value": "",
                    "voltage": "±18V",
                    "ic_subgroup": "analog",
                },
                "category_slug": "electronics.ics.analog",
                "suggested_category_en": "Analog ICs",
                "suggested_category_de": "Analog-ICs",
                "confidence": 0.96,
            }
            return (
                template.format(
                    target_language=target_language,
                    language_label=language_label,
                    existing_categories=formatted_paths,
                )
                + "\n\nSingle-Crop Mode: Output strictly one JSON object for the cropped component with `ocr_text` FIRST:\n"
                + json.dumps(crop_example, ensure_ascii=False, indent=2)
            )

        example_item = {
            "ocr_text": "2A572M\nL072CP",
            "component_class": "ic",
            "suggested_name": "TL072CP",
            "description": (
                "Rauscharmer zweifacher JFET-Operationsverstärker, DIP-8"
                if target_language == "de"
                else "Low-Noise Dual JFET-Input Operational Amplifier, DIP-8"
            ),
            "category_slug": "electronics.ics.analog",
            "category_path": (
                ["Elektronik", "Integrierte Schaltkreise", "Analog-ICs"]
                if target_language == "de"
                else ["Electronics", "Integrated Circuits", "Analog ICs"]
            ),
            "suggested_category_en": "Analog ICs",
            "suggested_category_de": "Analog-ICs",
            "mpn": "TL072CP",
            "manufacturer": "Texas Instruments",
            "package": "DIP-8",
            "footprint": "Package_DIP:DIP-8_W7.62mm",
            "value": "",
            "voltage": "±18V",
            "ic_subgroup": "analog",
            "quantity": 1,
            "ymin": 0.12,
            "xmin": 0.28,
            "ymax": 0.27,
            "xmax": 0.72,
            "confidence": 0.96,
        }
        return (
            template.format(
                target_language=target_language,
                language_label=language_label,
                existing_categories=formatted_paths,
            )
            + "\n\nExample JSON format:\n"
            + json.dumps({"components": [example_item]}, ensure_ascii=False, indent=2)
        )

    @classmethod
    async def capture_from_text(
        cls,
        session: AsyncSession,
        prompt_text: str,
        target_language: Literal["en", "de"] = "en",
        *,
        job_id: str | None = None,
    ) -> CaptureInferenceOutcome:
        return await cls.capture_multimodal(
            session=session,
            prompt_text=prompt_text,
            image_bytes=None,
            target_language=target_language,
            job_id=job_id,
        )

    @classmethod
    async def capture_multimodal(
        cls,
        session: AsyncSession,
        prompt_text: str = "",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        target_language: Literal["en", "de"] = "en",
        *,
        job_id: str | None = None,
        record_usage: bool = True,
        is_crop: bool = False,
        provider_override: str | None = None,
        model_override: str | None = None,
        plugin_type: str = "electronics",
    ) -> CaptureInferenceOutcome:
        llm_cfg = await SettingsService.get_effective_llm_config(session)
        clean_prov_override = (provider_override or "").strip()
        clean_model_override = (model_override or "").strip()
        if clean_prov_override in ("openai_compatible", "gemini", "anthropic") or clean_model_override:
            eff_prov: Literal["openai_compatible", "gemini", "anthropic"] = (
                clean_prov_override  # type: ignore[assignment]
                if clean_prov_override in ("openai_compatible", "gemini", "anthropic")
                else llm_cfg.provider
            )
            profile = await SettingsService.get_provider_profile(session, eff_prov)
            eff_model = clean_model_override or profile.model
            llm_cfg = EffectiveLLMConfig(
                provider=eff_prov,
                base_url=profile.base_url,
                model=eff_model,
                api_key=profile.api_key,
                has_secret_key=bool(profile.api_key and profile.api_key != "not-needed"),
                masked_api_key=llm_cfg.masked_api_key,
                timeout_seconds=llm_cfg.timeout_seconds,
                auto_llm_on_empty_prescan=llm_cfg.auto_llm_on_empty_prescan,
                verify_ssl=llm_cfg.verify_ssl,
            )

        from app.services.plugin_service import get_plugin_loader_service

        clean_prompt = (prompt_text or "").strip()
        req_plugin = (plugin_type or "electronics").strip().lower() or "electronics"
        if req_plugin == "electronics" and _looks_like_fasteners_text(clean_prompt):
            eff_plugin = "fasteners"
        elif req_plugin in ("electronics", "fasteners", "filament", "literature"):
            eff_plugin = req_plugin
        elif get_plugin_loader_service().get_plugin(req_plugin) is not None:
            eff_plugin = req_plugin
        else:
            eff_plugin = "electronics"

        all_categories = await InventoryService.list_categories(session)
        domain_categories = await InventoryService.list_categories(session, plugin_type=eff_plugin)
        cat_paths_map = await InventoryService.build_category_paths(session, locale=target_language)
        existing_paths = sorted(cat_paths_map.values(), key=lambda p: " > ".join(p))
        prompt_index_lines = await CategoryResolverService.build_prompt_index(
            session,
            locale=target_language,
            plugin_type=eff_plugin,
        )
        system_prompt = cls._build_system_prompt(
            target_language,
            existing_paths,
            is_crop=is_crop,
            category_index_lines=prompt_index_lines,
            plugin_type=eff_plugin,
        )

        if eff_plugin == "fasteners":
            base_vision_prompt = FASTENERS_CROP_VISION_PROMPT if is_crop else FASTENERS_VISION_PROMPT
        else:
            base_vision_prompt = DEFAULT_CROP_VISION_PROMPT if is_crop else DEFAULT_VISION_PROMPT
        if image_bytes and clean_prompt:
            effective_user_text = f"{base_vision_prompt}\nAdditional user hint: {clean_prompt}"
        elif image_bytes:
            effective_user_text = base_vision_prompt
        else:
            effective_user_text = clean_prompt

        provider = llm_cfg.provider
        eff_job_id = job_id or f"sync-{uuid.uuid4().hex[:8]}"
        raw_payload: Any = None
        warning_msg: str | None = None
        warning_msg_en: str | None = None
        used_fallback = False
        _provider_token_usage.set(None)
        crop_ctx_token = _crop_inference_mode.set(bool(is_crop))
        override_tok = None

        if eff_plugin == "fasteners":
            override_tok = _custom_schema_override.set(
                {
                    "name": "BeakerFastenersCropCapture" if is_crop else "BeakerFastenersCapture",
                    "openai": (
                        _build_fasteners_openai_crop_schema()
                        if is_crop
                        else _build_fasteners_openai_multi_schema()
                    ),
                    "gemini": (
                        _build_fasteners_gemini_crop_schema()
                        if is_crop
                        else _build_fasteners_gemini_multi_schema()
                    ),
                    "tail_instruction": (
                        "Output strictly valid raw JSON with a single root object for this cropped fastener compartment (include 'fill_level' and 'attributes'; NEVER count individual screws)."
                        if is_crop
                        else "Output strictly valid raw JSON with a single root object containing 'components' (one separate bounding-box entry per assortment compartment; NEVER 1 box for the whole tray and NEVER count individual screws)."
                    ),
                }
            )
        elif eff_plugin not in ("electronics", "filament", "literature"):
            custom_plugin = get_plugin_loader_service().get_plugin(eff_plugin)
            if custom_plugin is not None:
                safe_name = re.sub(r"[^A-Za-z0-9_]", "", custom_plugin.name.title()) or "Custom"
                override_tok = _custom_schema_override.set(
                    {
                        "name": f"Beaker{safe_name}{'Crop' if is_crop else ''}Capture",
                        "openai": _build_generic_plugin_openai_schema(custom_plugin, is_crop=is_crop),
                        "gemini": _build_generic_plugin_gemini_schema(custom_plugin, is_crop=is_crop),
                        "tail_instruction": (
                            f"Output strictly valid raw JSON with a single root object for this cropped {custom_plugin.display_name} item."
                            if is_crop
                            else f"Output strictly valid raw JSON with a single root object containing 'components' for {custom_plugin.display_name}."
                        ),
                    }
                )
        t0 = time.perf_counter()

        try:
            raw_payload = await cls._dispatch_provider(
                llm_cfg,
                system_prompt,
                effective_user_text,
                image_bytes=image_bytes,
                mime_type=mime_type,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            used_fallback = True
            warning_msg = describe_llm_provider_error(
                exc,
                provider=provider,
                endpoint=llm_cfg.base_url,
                model=llm_cfg.model,
                lang=target_language,
            )
            warning_msg_en = describe_guru_capture_error_en(
                exc,
                provider=provider,
                endpoint=llm_cfg.base_url,
                model=llm_cfg.model,
            )
            raw_payload = cls._heuristic_fallback(
                clean_prompt,
                target_language,
                has_image=bool(image_bytes),
                plugin_type=eff_plugin,
            )
        finally:
            if override_tok is not None:
                _custom_schema_override.reset(override_tok)
            _crop_inference_mode.reset(crop_ctx_token)

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        reported_usage = _provider_token_usage.get()
        if used_fallback:
            p_tokens, c_tokens, tot_tokens = 0, 0, 0
        elif reported_usage is not None and reported_usage.total_tokens > 0:
            p_tokens = reported_usage.prompt_tokens
            c_tokens = reported_usage.completion_tokens
            tot_tokens = reported_usage.total_tokens
        else:
            p_tokens = max(
                1,
                (len(system_prompt) + len(effective_user_text)) // 4 + (258 if image_bytes else 0),
            )
            c_tokens = max(1, len(json.dumps(raw_payload, default=str)) // 4)
            tot_tokens = p_tokens + c_tokens

        if record_usage:
            try:
                log_entry = AiUsageLog(
                    job_id=eff_job_id,
                    provider="heuristic_fallback" if used_fallback else provider,
                    model="offline_heuristic" if used_fallback else llm_cfg.model,
                    prompt_tokens=p_tokens,
                    completion_tokens=c_tokens,
                    total_tokens=tot_tokens,
                    duration_ms=elapsed_ms,
                )
                session.add(log_entry)
                await session.commit()
            except Exception:
                await session.rollback()

        items, detections = cls._group_and_postprocess_components(
            raw_payload,
            clean_prompt,
            target_language,
            existing_paths,
            has_image=bool(image_bytes),
            categories=all_categories or domain_categories,
            plugin_type=eff_plugin,
        )
        return CaptureInferenceOutcome(
            result=items[0],
            items=items,
            detections=detections,
            provider_used="heuristic_fallback" if used_fallback else f"{provider}:{llm_cfg.model}",
            latency_ms=elapsed_ms,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            total_tokens=tot_tokens,
            job_id=eff_job_id,
            used_fallback=used_fallback,
            warning=warning_msg,
            warning_en=warning_msg_en,
        )

    @classmethod
    async def auto_translate_missing_categories(
        cls,
        session: AsyncSession,
        *,
        lang: Literal["en", "de"] = "en",
    ) -> dict[str, Any]:
        """Batch-translate all one-sided categories (missing `name_en` or `name_de`) via configured LLM."""
        all_cats = await InventoryService.list_categories(session)
        by_id = {c.id: c for c in all_cats if c.id is not None}
        missing = [c for c in all_cats if c.id is not None and c.has_missing_translation]
        if not missing:
            return {
                "translated_count": 0,
                "remaining_count": 0,
                "used_fallback": False,
                "warning": None,
            }

        batch_items: list[dict[str, Any]] = []
        for c in missing:
            assert c.id is not None
            parent = by_id.get(c.parent_id) if c.parent_id else None
            batch_items.append(
                {
                    "id": c.id,
                    "slug": c.slug,
                    "domain": c.plugin_type or "electronics",
                    "parent_en": parent.name_en if parent else "",
                    "parent_de": (parent.name_de or "") if parent else "",
                    "name_en": c.name_en or "",
                    "name_de": c.name_de or "",
                }
            )

        openai_schema = {
            "type": "object",
            "properties": {
                "translations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer"},
                            "name_en": {"type": "string"},
                            "name_de": {"type": "string"},
                        },
                        "required": ["id", "name_en", "name_de"],
                    },
                }
            },
            "required": ["translations"],
        }
        gemini_schema = {
            "type": "OBJECT",
            "properties": {
                "translations": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "id": {"type": "INTEGER"},
                            "name_en": {"type": "STRING"},
                            "name_de": {"type": "STRING"},
                        },
                        "required": ["id", "name_en", "name_de"],
                    },
                }
            },
            "required": ["translations"],
        }

        sys_prompt = (
            "You are a bilingual (English & German) electronics and makerspace taxonomy translator for BEAKER. "
            "For each category entry in the input list, keep the existing non-empty label unchanged and fill in "
            "concise, idiomatic workshop terminology for the missing language (`name_en` and `name_de`). "
            "Return strictly valid JSON with root key `translations`."
        )
        user_prompt = json.dumps({"categories": batch_items}, ensure_ascii=False, indent=2)

        llm_cfg = await SettingsService.get_effective_llm_config(session)
        _provider_token_usage.set(None)
        override_tok = _custom_schema_override.set(
            {
                "name": "BeakerCategoryBatchTranslation",
                "openai": openai_schema,
                "gemini": gemini_schema,
                "tail_instruction": (
                    "Output strictly valid raw JSON with root object `{\"translations\": [{\"id\": ..., \"name_en\": \"...\", \"name_de\": \"...\"}]}` "
                    "and no markdown fences."
                ),
            }
        )
        t0 = time.perf_counter()
        raw_resp: Any = None
        used_fallback = False
        warning_msg: str | None = None

        try:
            raw_resp = await cls._dispatch_provider(llm_cfg, sys_prompt, user_prompt)
        except Exception as exc:
            used_fallback = True
            warning_msg = describe_llm_provider_error(
                exc,
                provider=llm_cfg.provider,
                endpoint=llm_cfg.base_url,
                model=llm_cfg.model,
                lang=lang,
            )
        finally:
            _custom_schema_override.reset(override_tok)

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        if not used_fallback:
            usage = _provider_token_usage.get()
            p_tok = usage.prompt_tokens if (usage and usage.total_tokens > 0) else max(1, (len(sys_prompt) + len(user_prompt)) // 4)
            c_tok = usage.completion_tokens if (usage and usage.total_tokens > 0) else max(1, len(json.dumps(raw_resp, default=str)) // 4)
            session.add(
                AiUsageLog(
                    job_id=f"cat-i18n-{uuid.uuid4().hex[:8]}",
                    provider=llm_cfg.provider,
                    model=llm_cfg.model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=p_tok + c_tok,
                    duration_ms=elapsed_ms,
                )
            )

        parsed_rows: list[dict[str, Any]] = []
        if isinstance(raw_resp, dict) and isinstance(raw_resp.get("translations"), list):
            parsed_rows = [r for r in raw_resp["translations"] if isinstance(r, dict)]
        elif isinstance(raw_resp, list):
            parsed_rows = [r for r in raw_resp if isinstance(r, dict)]

        by_resp_id: dict[int, dict[str, Any]] = {}
        for row in parsed_rows:
            try:
                by_resp_id[int(row["id"])] = row
            except (KeyError, TypeError, ValueError):
                continue

        translated_count = 0
        for cat in missing:
            assert cat.id is not None
            cur_en = (cat.name_en or "").strip()
            cur_de = (cat.name_de or "").strip()
            new_en = cur_en
            new_de = cur_de

            llm_entry = by_resp_id.get(cat.id)
            if llm_entry is not None:
                if not new_en and str(llm_entry.get("name_en") or "").strip():
                    new_en = str(llm_entry["name_en"]).strip()
                if not new_de and str(llm_entry.get("name_de") or "").strip():
                    new_de = str(llm_entry["name_de"]).strip()

            if not new_en or not new_de:
                source_lbl = cur_en or cur_de
                glossary_hit = CategoryResolverService.lookup_glossary_translation(source_lbl)
                if glossary_hit is not None:
                    g_en, g_de, _ = glossary_hit
                    if not new_en:
                        new_en = g_en
                    if not new_de:
                        new_de = g_de
                elif CategoryResolverService.detect_label_language(source_lbl) == "both":
                    new_en = new_en or source_lbl
                    new_de = new_de or source_lbl

            if (new_en and new_en != cur_en) or (new_de and new_de != cur_de):
                cat.name_en = new_en
                cat.name_de = new_de or None
                translated_count += 1

        await session.commit()
        remaining = sum(1 for c in missing if c.has_missing_translation)
        return {
            "translated_count": translated_count,
            "remaining_count": remaining,
            "used_fallback": used_fallback,
            "warning": warning_msg if remaining > 0 else None,
        }

    @staticmethod
    async def get_usage_telemetry(session: AsyncSession, limit_recent: int = 12) -> dict[str, Any]:
        """Aggregate AiUsageLog token & latency statistics for /admin."""
        totals_row = (
            await session.execute(
                select(
                    func.count(AiUsageLog.id),
                    func.coalesce(func.sum(AiUsageLog.prompt_tokens), 0),
                    func.coalesce(func.sum(AiUsageLog.completion_tokens), 0),
                    func.coalesce(func.sum(AiUsageLog.total_tokens), 0),
                    func.coalesce(func.avg(AiUsageLog.duration_ms), 0.0),
                )
            )
        ).one()

        by_model_rows = (
            await session.execute(
                select(
                    AiUsageLog.provider,
                    AiUsageLog.model,
                    func.count(AiUsageLog.id),
                    func.coalesce(func.sum(AiUsageLog.prompt_tokens), 0),
                    func.coalesce(func.sum(AiUsageLog.completion_tokens), 0),
                    func.coalesce(func.sum(AiUsageLog.total_tokens), 0),
                    func.coalesce(func.avg(AiUsageLog.duration_ms), 0.0),
                )
                .group_by(AiUsageLog.provider, AiUsageLog.model)
                .order_by(func.sum(AiUsageLog.total_tokens).desc(), func.count(AiUsageLog.id).desc())
            )
        ).all()

        recent_logs = list(
            (
                await session.execute(
                    select(AiUsageLog)
                    .order_by(AiUsageLog.created_at.desc(), AiUsageLog.id.desc())
                    .limit(limit_recent)
                )
            )
            .scalars()
            .all()
        )

        return {
            "total_runs": int(totals_row[0] or 0),
            "prompt_tokens": int(totals_row[1] or 0),
            "completion_tokens": int(totals_row[2] or 0),
            "total_tokens": int(totals_row[3] or 0),
            "avg_duration_ms": int(round(float(totals_row[4] or 0.0))),
            "by_model": [
                {
                    "provider": str(r[0]),
                    "model": str(r[1]),
                    "runs": int(r[2] or 0),
                    "prompt_tokens": int(r[3] or 0),
                    "completion_tokens": int(r[4] or 0),
                    "total_tokens": int(r[5] or 0),
                    "avg_duration_ms": int(round(float(r[6] or 0.0))),
                }
                for r in by_model_rows
            ],
            "recent": [
                {
                    "id": row.id,
                    "job_id": row.job_id,
                    "provider": row.provider,
                    "model": row.model,
                    "prompt_tokens": row.prompt_tokens,
                    "completion_tokens": row.completion_tokens,
                    "total_tokens": row.total_tokens,
                    "duration_ms": row.duration_ms,
                    "created_at": row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at
                    else "",
                }
                for row in recent_logs
            ],
        }

    @staticmethod
    def get_initial_model_options(
        provider: str,
        current_model: str | None = None,
    ) -> list[str]:
        prov = provider if provider in FALLBACK_MODELS_BY_PROVIDER else "openai_compatible"
        options = list(FALLBACK_MODELS_BY_PROVIDER[prov])
        clean_curr = (current_model or "").strip()
        if clean_curr and clean_curr not in options:
            options.insert(0, clean_curr)
        return options

    @classmethod
    async def list_provider_models(
        cls,
        session: AsyncSession,
        *,
        provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        preferred_model: str | None = None,
        verify_ssl: bool | None = None,
        self_origin: str | None = None,
    ) -> ProviderModelsOutcome:
        """Fetch selectable models dynamically from the configured provider with safe fallback."""
        stored = await SettingsService.get_effective_llm_config(session)
        eff_provider: Literal["openai_compatible", "gemini", "anthropic"] = (
            provider if provider in ("openai_compatible", "gemini", "anthropic") else stored.provider
        )
        profile = await SettingsService.get_provider_profile(session, eff_provider)

        eff_base_url = normalize_llm_base_url(
            base_url,
            fallback=profile.base_url or "http://localhost:1234/v1",
        )
        eff_verify_ssl = stored.verify_ssl if verify_ssl is None else bool(verify_ssl)
        if api_key is None or api_key.strip() == "" or api_key.strip() == SECRET_MASK:
            eff_api_key = profile.api_key
        else:
            eff_api_key = api_key.strip()

        source: Literal["live", "fallback"] = "live"
        message: str | None = None
        models: list[str] = []

        verify_tok = _verify_ssl_context.set(eff_verify_ssl)
        origin_tok = _self_app_origin.set(self_origin) if self_origin else None
        try:
            if eff_provider == "openai_compatible":
                models = await cls._fetch_openai_models(eff_base_url, eff_api_key)
            elif eff_provider == "gemini":
                models = await cls._fetch_gemini_models(eff_api_key)
            elif eff_provider == "anthropic":
                models = await cls._fetch_anthropic_models(eff_api_key)
        except Exception as exc:
            source = "fallback"
            message = describe_llm_provider_error(
                exc,
                provider=eff_provider,
                endpoint=eff_base_url,
                model=preferred_model or profile.model,
                lang="en",
            )
        finally:
            if origin_tok is not None:
                _self_app_origin.reset(origin_tok)
            _verify_ssl_context.reset(verify_tok)

        if not models:
            source = "fallback"
            models = list(FALLBACK_MODELS_BY_PROVIDER[eff_provider])

        seen: set[str] = set()
        deduped: list[str] = []
        for m in models:
            clean_m = m.strip()
            if clean_m and clean_m not in seen:
                seen.add(clean_m)
                deduped.append(clean_m)
        models = deduped

        explicit_pref = (preferred_model or "").strip()
        target_model = explicit_pref or profile.model

        if explicit_pref or profile.has_saved_model:
            selected_model = target_model
            if selected_model and selected_model not in models:
                models.insert(0, selected_model)
        else:
            selected_model = target_model if target_model in models else models[0]

        return ProviderModelsOutcome(
            provider=eff_provider,
            models=models,
            selected_model=selected_model,
            source=source,
            message=message,
        )

    @staticmethod
    async def _fetch_openai_models(
        base_url: str,
        api_key: str | None = None,
        timeout_seconds: float = 4.0,
        *,
        verify_ssl: bool | None = None,
    ) -> list[str]:
        headers: dict[str, str] = {}
        if api_key and api_key.strip() and api_key.strip() != "not-needed":
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        eff_verify_setting = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        candidates = _candidate_local_urls(base_url)
        if not candidates:
            raise RuntimeError(
                f"LLM_BASE_URL ({base_url}) points to Beaker's own HTTP server instead of an external LLM endpoint."
            )

        last_exc: BaseException | None = None
        last_status: int | None = None
        last_snippet = ""
        for cand_url in candidates:
            try:
                eff_verify = resolve_llm_ssl_verify(eff_verify_setting, cand_url)
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(timeout_seconds, connect=2.5),
                    verify=eff_verify,
                ) as client:
                    resp = await client.get(f"{cand_url}/models", headers=headers)
                    if resp.status_code != 200:
                        last_status = resp.status_code
                        last_snippet = (resp.text or "")[:200]
                        break
                    payload = resp.json()

                raw_items = payload.get("data") or payload.get("models") or []
                all_ids: list[str] = []
                for item in raw_items:
                    if isinstance(item, dict):
                        mid = str(item.get("id") or item.get("name") or "").strip()
                        if mid:
                            all_ids.append(mid)
                    elif isinstance(item, str) and item.strip():
                        all_ids.append(item.strip())

                if not all_ids:
                    continue

                filtered = [
                    m
                    for m in all_ids
                    if not any(
                        skip in m.lower()
                        for skip in ("embedding", "embed-", "text-embedding", "whisper", "tts-", "dall-e")
                    )
                ]
                return filtered or all_ids
            except Exception as exc:
                last_exc = exc

        if last_status is not None or last_exc is not None:
            raise LLMProviderRequestError(
                provider="openai_compatible",
                endpoint=base_url,
                status_code=last_status,
                response_snippet=last_snippet,
                cause=last_exc,
            )
        raise RuntimeError(f"No models reported by {base_url}/models.")

    @staticmethod
    async def _fetch_gemini_models(
        api_key: str | None = None,
        timeout_seconds: float = 4.5,
        *,
        verify_ssl: bool | None = None,
    ) -> list[str]:
        clean_key = (api_key or "").strip()
        if not clean_key or clean_key == "not-needed":
            raise RuntimeError("Gemini API key is not configured yet.")

        eff_verify = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=3.0),
            verify=eff_verify,
        ) as client:
            resp = await client.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"pageSize": 100},
                headers={"x-goog-api-key": clean_key},
            )
            resp.raise_for_status()
            payload = resp.json()

        raw_models = payload.get("models") or []
        discovered: list[str] = []
        for entry in raw_models:
            if not isinstance(entry, dict):
                continue
            methods = entry.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            name = str(entry.get("name") or "").removeprefix("models/").strip()
            low = name.lower()
            if not name or any(skip in low for skip in ("embedding", "aqa", "-tts", "imagen", "veo", "lyria")):
                continue
            discovered.append(name)

        if not discovered:
            raise RuntimeError("No generative Gemini models returned by API.")

        def _gemini_rank(model_id: str) -> tuple[int, str]:
            low = model_id.lower()
            if low.startswith("gemini-2.5"):
                return (0, model_id)
            if low.startswith("gemini-2.0"):
                return (1, model_id)
            if low.startswith("gemini-"):
                return (2, model_id)
            return (3, model_id)

        discovered.sort(key=_gemini_rank)
        return discovered

    @staticmethod
    async def _fetch_anthropic_models(
        api_key: str | None = None,
        timeout_seconds: float = 4.5,
        *,
        verify_ssl: bool | None = None,
    ) -> list[str]:
        clean_key = (api_key or "").strip()
        if not clean_key or clean_key == "not-needed":
            raise RuntimeError("Anthropic API key is not configured yet.")

        eff_verify = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=3.0),
            verify=eff_verify,
        ) as client:
            resp = await client.get(
                "https://api.anthropic.com/v1/models",
                params={"limit": 100},
                headers={
                    "x-api-key": clean_key,
                    "anthropic-version": "2023-06-01",
                },
            )
            resp.raise_for_status()
            payload = resp.json()

        raw_data = payload.get("data") or []
        discovered = [
            str(entry.get("id")).strip()
            for entry in raw_data
            if isinstance(entry, dict) and entry.get("id")
        ]
        if not discovered:
            raise RuntimeError("No Anthropic models returned by API.")
        return discovered

    @classmethod
    async def test_connection(
        cls,
        session: AsyncSession,
        *,
        provider: Literal["openai_compatible", "gemini", "anthropic"] | None = None,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        verify_ssl: bool | None = None,
        self_origin: str | None = None,
        lang: Literal["en", "de"] = "en",
    ) -> LLMConnectionTestOutcome:
        """Execute a live structured-output health check against the configured/draft LLM endpoint."""
        stored = await SettingsService.get_effective_llm_config(session)
        eff_provider: Literal["openai_compatible", "gemini", "anthropic"] = (
            provider if provider in ("openai_compatible", "gemini", "anthropic") else stored.provider
        )
        profile = await SettingsService.get_provider_profile(session, eff_provider)
        eff_base_url = normalize_llm_base_url(
            base_url,
            fallback=profile.base_url or "http://localhost:1234/v1",
        )
        eff_model = model.strip() if model and model.strip() else profile.model
        eff_verify_ssl = stored.verify_ssl if verify_ssl is None else bool(verify_ssl)

        if api_key is None or api_key.strip() == "" or api_key.strip() == SECRET_MASK:
            eff_api_key = profile.api_key
        else:
            eff_api_key = api_key.strip()

        probe_cfg = EffectiveLLMConfig(
            provider=eff_provider,
            base_url=eff_base_url,
            model=eff_model,
            api_key=eff_api_key,
            has_secret_key=bool(eff_api_key and eff_api_key != "not-needed"),
            masked_api_key=SECRET_MASK if eff_api_key else "",
            timeout_seconds=15.0,
            verify_ssl=eff_verify_ssl,
        )

        system_prompt = cls._build_system_prompt("en", [["Electronics", "Resistors"]])
        probe_input = "10k 0805 1% SMD resistor"
        t0 = time.perf_counter()
        origin_tok = _self_app_origin.set(self_origin) if self_origin else None
        try:
            raw_payload = await cls._dispatch_provider(probe_cfg, system_prompt, probe_input)
            items, _ = cls._group_and_postprocess_components(
                raw_payload,
                probe_input,
                "en",
                [["Electronics", "Resistors"]],
                has_image=False,
            )
            elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return LLMConnectionTestOutcome(
                ok=True,
                provider=eff_provider,
                model=eff_model,
                latency_ms=elapsed_ms,
                message=f"Connected to {eff_provider} ({eff_model}) in {elapsed_ms} ms.",
                sample_name=items[0].suggested_name,
            )
        except Exception as exc:
            elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
            return LLMConnectionTestOutcome(
                ok=False,
                provider=eff_provider,
                model=eff_model,
                latency_ms=elapsed_ms,
                message=describe_llm_provider_error(
                    exc,
                    provider=eff_provider,
                    endpoint=eff_base_url,
                    model=eff_model,
                    lang=lang,
                ),
                sample_name=None,
                message_en=describe_llm_provider_error(
                    exc,
                    provider=eff_provider,
                    endpoint=eff_base_url,
                    model=eff_model,
                    lang="en",
                ),
            )
        finally:
            if origin_tok is not None:
                _self_app_origin.reset(origin_tok)

    @classmethod
    async def call_structured_json(
        cls,
        session: AsyncSession,
        *,
        system_prompt: str,
        user_text: str,
        openai_schema: dict[str, Any],
        gemini_schema: dict[str, Any],
        schema_name: str = "BeakerStructuredOutput",
        tail_instruction: str = "Output strictly valid raw JSON matching the requested schema without markdown fences.",
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Run a custom Structured Output JSON query across openai_compatible, gemini, or anthropic and log AiUsageLog."""
        llm_cfg = await SettingsService.get_effective_llm_config(session)
        override_tok = _custom_schema_override.set(
            {
                "name": schema_name,
                "openai": openai_schema,
                "gemini": gemini_schema,
                "tail_instruction": tail_instruction,
            }
        )
        usage_tok = _provider_token_usage.set(None)
        t0 = time.perf_counter()
        try:
            raw_resp = await cls._dispatch_provider(
                llm_cfg,
                system_prompt,
                user_text,
                image_bytes=image_bytes,
                mime_type=mime_type,
            )
        finally:
            _custom_schema_override.reset(override_tok)
            reported_usage = _provider_token_usage.get()
            _provider_token_usage.reset(usage_tok)

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        if reported_usage is not None and reported_usage.total_tokens > 0:
            p_tok = reported_usage.prompt_tokens
            c_tok = reported_usage.completion_tokens
        else:
            p_tok = max(
                1,
                (len(system_prompt) + len(user_text)) // 4 + (258 if image_bytes else 0),
            )
            c_tok = max(1, len(json.dumps(raw_resp, default=str)) // 4)

        try:
            session.add(
                AiUsageLog(
                    job_id=job_id or f"struct-{uuid.uuid4().hex[:10]}",
                    provider=llm_cfg.provider,
                    model=llm_cfg.model,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=p_tok + c_tok,
                    duration_ms=elapsed_ms,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()

        if isinstance(raw_resp, dict):
            return raw_resp
        return {"items": raw_resp}

    @classmethod
    async def _dispatch_provider(
        cls,
        cfg: EffectiveLLMConfig,
        system_prompt: str,
        user_text: str,
        *,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> Any:
        media_kwargs: dict[str, Any] = (
            {"image_bytes": image_bytes, "mime_type": mime_type}
            if image_bytes is not None
            else {}
        )
        verify_tok = _verify_ssl_context.set(bool(cfg.verify_ssl))
        try:
            if cfg.provider == "openai_compatible":
                return await cls._call_openai_compatible(
                    system_prompt,
                    user_text,
                    base_url=cfg.base_url,
                    model=cfg.model,
                    api_key=cfg.api_key,
                    timeout_seconds=cfg.timeout_seconds,
                    **media_kwargs,
                )
            if cfg.provider == "gemini":
                return await cls._call_gemini(
                    system_prompt,
                    user_text,
                    model=cfg.model,
                    api_key=cfg.api_key,
                    **media_kwargs,
                )
            if cfg.provider == "anthropic":
                return await cls._call_anthropic(
                    system_prompt,
                    user_text,
                    model=cfg.model,
                    api_key=cfg.api_key,
                    **media_kwargs,
                )
            raise ValueError(f"Unsupported LLM_PROVIDER: {cfg.provider}")
        finally:
            _verify_ssl_context.reset(verify_tok)

    @classmethod
    def _normalize_raw_components(cls, raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, list):
            return [c for c in raw if isinstance(c, dict)]
        if isinstance(raw, dict):
            comps = raw.get("components")
            if isinstance(comps, list):
                return [c for c in comps if isinstance(c, dict)]
            if raw.get("suggested_name") or raw.get("mpn") or raw.get("ocr_text"):
                return [raw]
        return []

    @classmethod
    def _group_and_postprocess_components(
        cls,
        raw: Any,
        prompt_text: str,
        target_language: Literal["en", "de"],
        existing_paths: list[list[str]],
        *,
        has_image: bool = False,
        categories: list[Category] | None = None,
        plugin_type: str = "electronics",
    ) -> tuple[list[LLMCaptureResult], list[DetectedBox]]:
        from plugins.fasteners.schema import (
            extract_fastener_attributes_from_text,
            infer_fastener_category_slug,
        )

        eff_default_plugin = (plugin_type or "electronics").strip().lower() or "electronics"
        raw_list = cls._normalize_raw_components(raw)
        if not raw_list:
            fallback_obj = cls._heuristic_fallback(
                prompt_text,
                target_language,
                has_image=has_image,
                plugin_type=eff_default_plugin,
            )
            raw_list = cls._normalize_raw_components(fallback_obj)

        existing_tuples = {tuple(p.lower() for p in path) for path in existing_paths}
        fp_service = get_footprint_service()

        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        ordered_keys: list[tuple[str, str, str]] = []

        for idx, c in enumerate(raw_list):
            nested_attrs = c.get("attributes") if isinstance(c.get("attributes"), dict) else {}
            raw_slug_hint = str(c.get("category_slug") or "").strip()
            raw_cat_path_hint = c.get("category_path")
            cat_root_hint = (
                str(raw_cat_path_hint[0]).strip().lower()
                if isinstance(raw_cat_path_hint, list) and raw_cat_path_hint
                else str(raw_cat_path_hint or "").strip().lower()
            )
            has_fastener_fields = any(
                bool(str(c.get(k) or nested_attrs.get(k) or "").strip())
                for k in ("thread", "head_type", "drive", "standard")
            )
            item_plugin = str(c.get("plugin_type") or eff_default_plugin).strip().lower() or "electronics"
            if (
                raw_slug_hint.startswith("fasteners")
                or any(tok in cat_root_hint for tok in ("fastener", "eisenwaren", "schraub", "verbindungselement"))
                or has_fastener_fields
            ):
                item_plugin = "fasteners"

            if item_plugin == "fasteners":
                ocr_raw = str(c.get("ocr_text") or c.get("part_marking") or "").strip() or None
                raw_sugg_name = str(c.get("suggested_name") or "").strip()
                raw_desc = str(c.get("description") or "").strip()
                parsed_hint = extract_fastener_attributes_from_text(
                    " ".join(x for x in (raw_sugg_name, ocr_raw or "", raw_desc, prompt_text) if x)
                )
                fastener_attrs: dict[str, Any] = {}
                for f_key in ("thread", "length", "standard", "material", "head_type", "drive"):
                    explicit_val = str(c.get(f_key) or nested_attrs.get(f_key) or "").strip()
                    val_out = explicit_val or str(parsed_hint.get(f_key) or "").strip()
                    if val_out:
                        fastener_attrs[f_key] = val_out
                fill_lvl = _normalize_fill_level(
                    c.get("fill_level") or nested_attrs.get("fill_level"),
                    default="FULL",
                )
                sugg_name = raw_sugg_name
                if not sugg_name:
                    parts_lbl = [
                        fastener_attrs.get("head_type", ""),
                        fastener_attrs.get("standard", ""),
                        fastener_attrs.get("thread", ""),
                        fastener_attrs.get("length", ""),
                        fastener_attrs.get("material", ""),
                    ]
                    sugg_name = " ".join(p for p in parts_lbl if p).strip() or (
                        "Normteil / Schraube" if target_language == "de" else "Fastener"
                    )
                raw_qty = c.get("quantity") or c.get("detected_quantity") or 1
                try:
                    qty_int = max(1, int(raw_qty))
                except (TypeError, ValueError):
                    qty_int = 1
                if has_image:
                    # Never count loose screws inside an assortment compartment photo
                    qty_int = 1

                conf_raw = c.get("confidence", 0.9)
                try:
                    conf = max(0.0, min(1.0, float(conf_raw)))
                except (TypeError, ValueError):
                    conf = 0.9

                box_coords = _parse_normalized_box(c) if has_image else None
                # Keep every compartment bounding box separate in assortment box photos!
                group_key = (f"__fasteners_compartment_{idx}", sugg_name.lower(), fill_lvl or "FULL")
                default_fastener_cat = (
                    ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen"]
                    if target_language == "de"
                    else ["Fasteners & Hardware", "Screws & Bolts"]
                )
                cat_path_raw = c.get("category_path") or default_fastener_cat
                raw_slug = raw_slug_hint or infer_fastener_category_slug(
                    " ".join(x for x in (sugg_name, raw_desc, ocr_raw or "") if x)
                )
                raw_sugg_en = str(c.get("suggested_category_en") or "").strip() or None
                raw_sugg_de = str(c.get("suggested_category_de") or "").strip() or None
                norm_model = LLMCaptureResult(
                    plugin_type="fasteners",
                    suggested_name=sugg_name,
                    description=raw_desc,
                    category_slug=raw_slug,
                    category_path=cat_path_raw,
                    suggested_category_en=raw_sugg_en,
                    suggested_category_de=raw_sugg_de,
                    suggested_unit=str(c.get("suggested_unit") or "pcs").strip() or "pcs",
                    detected_quantity=qty_int,
                    fill_level=fill_lvl,
                    attributes=fastener_attrs,
                    ocr_text=ocr_raw,
                    confidence=conf,
                )
                if categories is not None and len(categories) > 0:
                    fastener_cats = [
                        cat for cat in categories if (cat.plugin_type or "electronics") == "fasteners"
                    ] or categories
                    resolved = CategoryResolverService.resolve_llm_category(
                        fastener_cats,
                        category_slug=raw_slug,
                        category_path=norm_model.category_path,
                        suggested_category_en=raw_sugg_en,
                        suggested_category_de=raw_sugg_de,
                        target_language=target_language,
                        plugin_type="fasteners",
                    )
                    norm_model.category_slug = resolved.category_slug
                    norm_model.category_path = resolved.category_path
                    norm_model.suggested_category_en = resolved.suggested_category_en
                    norm_model.suggested_category_de = resolved.suggested_category_de
                    norm_model.is_new_category = resolved.is_new_category
                else:
                    target_tuple = tuple(p.lower() for p in norm_model.category_path)
                    norm_model.is_new_category = target_tuple not in existing_tuples

                groups[group_key] = {
                    "item": norm_model,
                    "raw_boxes": [
                        {
                            "coords": box_coords,
                            "label": sugg_name,
                            "ocr_text": ocr_raw,
                            "package": fastener_attrs.get("thread") or None,
                            "confidence": conf,
                        }
                    ]
                    if box_coords
                    else [],
                }
                ordered_keys.append(group_key)
                continue

            if item_plugin not in ("electronics", "fasteners", "filament", "literature"):
                from app.services.plugin_service import get_plugin_loader_service

                custom_plugin = get_plugin_loader_service().get_plugin(item_plugin)
                ocr_raw = str(c.get("ocr_text") or c.get("part_marking") or "").strip() or None
                raw_sugg_name = str(c.get("suggested_name") or "").strip()
                raw_desc = str(c.get("description") or "").strip()
                custom_attrs: dict[str, Any] = {}
                if custom_plugin is not None:
                    for attr_def in custom_plugin.attributes:
                        raw_v = c.get(attr_def.key)
                        if raw_v is None:
                            raw_v = nested_attrs.get(attr_def.key)
                        if raw_v is not None and str(raw_v).strip() != "":
                            custom_attrs[attr_def.key] = (
                                raw_v if isinstance(raw_v, (bool, int, float)) else str(raw_v).strip()
                            )
                for k_extra, v_extra in nested_attrs.items():
                    if k_extra not in custom_attrs and v_extra is not None and str(v_extra).strip() != "":
                        custom_attrs[k_extra] = (
                            v_extra if isinstance(v_extra, (bool, int, float)) else str(v_extra).strip()
                        )
                sugg_name = raw_sugg_name or (
                    custom_plugin.display_name if custom_plugin else item_plugin.title()
                )
                raw_qty = c.get("quantity") or c.get("detected_quantity") or 1
                try:
                    qty_int = max(1, int(raw_qty))
                except (TypeError, ValueError):
                    qty_int = 1
                conf_raw = c.get("confidence", 0.9)
                try:
                    conf = max(0.0, min(1.0, float(conf_raw)))
                except (TypeError, ValueError):
                    conf = 0.9
                box_coords = _parse_normalized_box(c) if has_image else None
                default_cat = [custom_plugin.display_name] if custom_plugin else [item_plugin.title()]
                cat_path_raw = c.get("category_path") or default_cat
                raw_sugg_en = str(c.get("suggested_category_en") or "").strip() or None
                raw_sugg_de = str(c.get("suggested_category_de") or "").strip() or None
                norm_model = LLMCaptureResult(
                    plugin_type=item_plugin,
                    suggested_name=sugg_name,
                    description=raw_desc,
                    category_slug=raw_slug_hint or None,
                    category_path=cat_path_raw,
                    suggested_category_en=raw_sugg_en,
                    suggested_category_de=raw_sugg_de,
                    suggested_unit=str(
                        c.get("suggested_unit")
                        or (custom_plugin.default_unit if custom_plugin else "pcs")
                    ).strip()
                    or "pcs",
                    detected_quantity=qty_int,
                    attributes=custom_attrs,
                    ocr_text=ocr_raw,
                    confidence=conf,
                )
                if categories is not None and len(categories) > 0:
                    domain_cats = [
                        cat for cat in categories if (cat.plugin_type or "electronics") == item_plugin
                    ] or categories
                    resolved = CategoryResolverService.resolve_llm_category(
                        domain_cats,
                        category_slug=norm_model.category_slug,
                        category_path=norm_model.category_path,
                        suggested_category_en=raw_sugg_en,
                        suggested_category_de=raw_sugg_de,
                        target_language=target_language,
                        plugin_type=item_plugin,
                    )
                    norm_model.category_slug = resolved.category_slug
                    norm_model.category_path = resolved.category_path
                    norm_model.suggested_category_en = resolved.suggested_category_en
                    norm_model.suggested_category_de = resolved.suggested_category_de
                    norm_model.is_new_category = resolved.is_new_category
                else:
                    target_tuple = tuple(p.lower() for p in norm_model.category_path)
                    norm_model.is_new_category = target_tuple not in existing_tuples

                group_key = (f"__custom_{item_plugin}_{idx}", sugg_name.lower(), "1")
                groups[group_key] = {
                    "item": norm_model,
                    "raw_boxes": [
                        {
                            "coords": box_coords,
                            "label": sugg_name,
                            "ocr_text": ocr_raw,
                            "package": None,
                            "confidence": conf,
                        }
                    ]
                    if box_coords
                    else [],
                }
                ordered_keys.append(group_key)
                continue

            merged_attrs = {
                "component_class": c.get("component_class") or nested_attrs.get("component_class"),
                "footprint": c.get("footprint") or nested_attrs.get("footprint"),
                "package": c.get("package") or nested_attrs.get("package"),
                "manufacturer": c.get("manufacturer") or nested_attrs.get("manufacturer"),
                "mpn": c.get("mpn") or nested_attrs.get("mpn"),
                "voltage": c.get("voltage") or nested_attrs.get("voltage"),
                "value": c.get("value") or nested_attrs.get("value"),
                "ic_subgroup": c.get("ic_subgroup") or nested_attrs.get("ic_subgroup"),
                "datasheet_url": c.get("datasheet_url") or nested_attrs.get("datasheet_url"),
            }
            attrs = ElectronicsAttributes.model_validate(merged_attrs).to_clean_dict()

            fp_query = attrs.get("footprint") or attrs.get("package")
            if fp_query:
                matched_fp = fp_service.resolve_one(str(fp_query))
                if matched_fp and (
                    not attrs.get("footprint") or ":" not in str(attrs.get("footprint", ""))
                ):
                    attrs["footprint"] = matched_fp["id"]

            ocr_raw = str(c.get("ocr_text") or c.get("part_marking") or "").strip() or None
            mpn_val = str(attrs.get("mpn") or "").strip()
            pkg_val = str(attrs.get("package") or "").strip()
            val_str = str(attrs.get("value") or "").strip()
            raw_sugg_name = str(c.get("suggested_name") or "").strip()

            # 1. Expand narrow-package short-code MPNs (e.g. TI L072CP -> TL072CP)
            if mpn_val:
                exp_mpn, exp_mfr = _expand_short_ic_mpn(mpn_val)
                if exp_mpn:
                    old_mpn = mpn_val
                    mpn_val = exp_mpn
                    attrs["mpn"] = exp_mpn
                    if exp_mfr and not attrs.get("manufacturer"):
                        attrs["manufacturer"] = exp_mfr
                    if raw_sugg_name:
                        raw_sugg_name = re.sub(
                            rf"\b{re.escape(old_mpn)}\b",
                            exp_mpn,
                            raw_sugg_name,
                            flags=re.IGNORECASE,
                        )

            # 2. Guard against generic DIP-8 NE555/NE555P hallucinations when '555' is absent from OCR & prompt
            ocr_upper = (ocr_raw or "").upper()
            prompt_upper = (prompt_text or "").upper()
            if (has_image or ocr_raw) and "555" not in ocr_upper and "555" not in prompt_upper:
                if mpn_val and _HALLUCINATED_555_RE.search(mpn_val):
                    mpn_val = ""
                    attrs.pop("mpn", None)
                if raw_sugg_name and _HALLUCINATED_555_RE.search(raw_sugg_name):
                    raw_sugg_name = ""

            # 3. Strictly reconcile MPN / short-codes from ocr_text tokens when MPN is missing or still truncated
            if ocr_raw:
                ocr_tokens = [t.strip() for t in re.split(r"[\s,;|]+", ocr_raw) if t.strip()]
                for tok in ocr_tokens:
                    exp_mpn, exp_mfr = _expand_short_ic_mpn(tok)
                    if exp_mpn:
                        if not mpn_val or mpn_val.upper() == tok.upper():
                            mpn_val = exp_mpn
                            attrs["mpn"] = exp_mpn
                        if exp_mfr and not attrs.get("manufacturer"):
                            attrs["manufacturer"] = exp_mfr
                        if raw_sugg_name:
                            raw_sugg_name = re.sub(
                                rf"\b{re.escape(tok)}\b",
                                exp_mpn,
                                raw_sugg_name,
                                flags=re.IGNORECASE,
                            )
                        break
                if not mpn_val:
                    for tok in ocr_tokens:
                        clean_tok = tok.strip(",;()[]")
                        if _CLEAN_OCR_MPN_RE.match(clean_tok):
                            mpn_val = clean_tok.upper()
                            attrs["mpn"] = mpn_val
                            break

            sugg_name = (raw_sugg_name or mpn_val or "").strip()
            if not sugg_name:
                cls_lbl = str(c.get("component_class") or c.get("label") or "Component").strip()
                sugg_name = f"{pkg_val} {cls_lbl}".strip() if pkg_val else cls_lbl.title()

            raw_qty = c.get("quantity") or c.get("detected_quantity") or 1
            try:
                qty_int = max(1, int(raw_qty))
            except (TypeError, ValueError):
                qty_int = 1

            conf_raw = c.get("confidence", 0.88)
            try:
                conf = max(0.0, min(1.0, float(conf_raw)))
            except (TypeError, ValueError):
                conf = 0.88

            box_coords = _parse_normalized_box(c) if has_image else None

            # Group identical components (same clean MPN or same specific name+package+value);
            # keep unreadable/generic components separate if others have distinct MPNs.
            identity_token = (mpn_val or sugg_name).lower().strip()
            if not mpn_val and not val_str and not ocr_raw and has_image and len(raw_list) > 1:
                group_key = (f"__unmarked_{idx}_{identity_token}", pkg_val.upper(), "")
            else:
                group_key = (identity_token, pkg_val.upper(), val_str.lower())

            if group_key not in groups:
                cat_path_raw = c.get("category_path") or ["Electronics"]
                raw_slug = str(c.get("category_slug") or "").strip() or None
                raw_sugg_en = str(c.get("suggested_category_en") or "").strip() or None
                raw_sugg_de = str(c.get("suggested_category_de") or "").strip() or None
                norm_model = LLMCaptureResult(
                    suggested_name=sugg_name,
                    description=str(c.get("description") or "").strip(),
                    category_slug=raw_slug,
                    category_path=cat_path_raw,
                    suggested_category_en=raw_sugg_en,
                    suggested_category_de=raw_sugg_de,
                    suggested_unit=str(c.get("suggested_unit") or "pcs").strip() or "pcs",
                    detected_quantity=qty_int,
                    attributes=attrs,
                    ocr_text=ocr_raw,
                    confidence=conf,
                )
                if categories is not None and len(categories) > 0:
                    resolved = CategoryResolverService.resolve_llm_category(
                        categories,
                        category_slug=raw_slug,
                        category_path=norm_model.category_path,
                        suggested_category_en=raw_sugg_en,
                        suggested_category_de=raw_sugg_de,
                        target_language=target_language,
                        plugin_type="electronics",
                    )
                    norm_model.category_slug = resolved.category_slug
                    norm_model.category_path = resolved.category_path
                    norm_model.suggested_category_en = resolved.suggested_category_en
                    norm_model.suggested_category_de = resolved.suggested_category_de
                    norm_model.is_new_category = resolved.is_new_category
                else:
                    target_tuple = tuple(p.lower() for p in norm_model.category_path)
                    norm_model.is_new_category = target_tuple not in existing_tuples
                groups[group_key] = {
                    "item": norm_model,
                    "raw_boxes": [
                        {
                            "coords": box_coords,
                            "label": mpn_val or sugg_name,
                            "ocr_text": ocr_raw,
                            "package": pkg_val or None,
                            "confidence": conf,
                        }
                    ]
                    if box_coords
                    else [],
                }
                ordered_keys.append(group_key)
            else:
                grp = groups[group_key]
                existing_item: LLMCaptureResult = grp["item"]
                existing_item.detected_quantity += qty_int
                existing_item.confidence = round(max(existing_item.confidence, conf), 3)
                if ocr_raw and not existing_item.ocr_text:
                    existing_item.ocr_text = ocr_raw
                for k_attr, v_attr in attrs.items():
                    if v_attr and not existing_item.attributes.get(k_attr):
                        existing_item.attributes[k_attr] = v_attr
                if box_coords:
                    grp["raw_boxes"].append(
                        {
                            "coords": box_coords,
                            "label": mpn_val or existing_item.suggested_name,
                            "ocr_text": ocr_raw,
                            "package": pkg_val or None,
                            "confidence": conf,
                        }
                    )

        final_items: list[LLMCaptureResult] = []
        all_detections: list[DetectedBox] = []

        for g_idx, g_key in enumerate(ordered_keys, start=1):
            grp = groups[g_key]
            item_obj: LLMCaptureResult = grp["item"]
            item_boxes: list[DetectedBox] = []
            for rb in grp["raw_boxes"]:
                ymin, xmin, ymax, xmax = rb["coords"]
                dbox = DetectedBox(
                    group_index=g_idx,
                    label=rb["label"],
                    ymin=ymin,
                    xmin=xmin,
                    ymax=ymax,
                    xmax=xmax,
                    ocr_text=rb["ocr_text"],
                    package=rb["package"],
                    confidence=rb["confidence"],
                )
                item_boxes.append(dbox)
                all_detections.append(dbox)

            item_obj.boxes = item_boxes
            if item_boxes:
                b0 = item_boxes[0]
                item_obj.bbox = [b0.ymin, b0.xmin, b0.ymax, b0.xmax]
            final_items.append(item_obj)

        return final_items, all_detections

    @staticmethod
    async def _call_openai_compatible(
        system_prompt: str,
        user_text: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        verify_ssl: bool | None = None,
    ) -> Any:
        settings = get_settings()
        configured_url = normalize_llm_base_url(
            base_url,
            fallback=settings.llm_base_url or "http://localhost:1234/v1",
        )
        eff_verify_setting = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        eff_model = model or settings.llm_model
        eff_key = api_key if api_key is not None else settings.llm_api_key
        base_timeout = timeout_seconds or settings.llm_timeout_seconds
        eff_timeout = max(float(base_timeout), 90.0 if image_bytes else 25.0)

        headers = {"Content-Type": "application/json"}
        if eff_key and eff_key.strip() and eff_key.strip() != "not-needed":
            headers["Authorization"] = f"Bearer {eff_key.strip()}"

        user_content: str | list[dict[str, Any]]
        if image_bytes:
            b64_str = base64.b64encode(image_bytes).decode("ascii")
            user_content = [
                {"type": "text", "text": user_text},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_str}"},
                },
            ]
        else:
            user_content = user_text

        custom_override = _custom_schema_override.get()
        is_crop = _crop_inference_mode.get()
        if custom_override is not None:
            schema_dict = custom_override["openai"]
            schema_name = str(custom_override.get("name") or "BeakerStructuredOutput")
        else:
            schema_dict = _build_openai_crop_schema() if is_crop else _build_openai_multi_schema()
            schema_name = "BeakerCropComponentCapture" if is_crop else "BeakerComponentCapture"
        payload: dict[str, Any] = {
            "model": eff_model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema_dict},
            },
        }

        candidates = _candidate_local_urls(configured_url)
        if not candidates:
            raise LLMProviderRequestError(
                provider="openai_compatible",
                endpoint=configured_url,
                model=eff_model,
                cause=RuntimeError(
                    f"LLM_BASE_URL ({configured_url}) points to Beaker's own HTTP server instead of an external LLM endpoint."
                ),
            )
        last_exc: BaseException | None = None
        last_status: int | None = None
        last_body = ""
        resp: httpx.Response | None = None

        timeout = httpx.Timeout(eff_timeout, connect=6.0)
        eff_verify = resolve_llm_ssl_verify(eff_verify_setting, candidates[0])
        async with httpx.AsyncClient(timeout=timeout, verify=eff_verify) as client:
            for cand_base in candidates:
                endpoint = f"{cand_base}/chat/completions"
                try:
                    resp = await client.post(endpoint, headers=headers, json=payload)
                    if resp.status_code == 200:
                        break
                    if resp.status_code == 400:
                        fb_payload = dict(payload)
                        fb_payload["response_format"] = {"type": "json_object"}
                        resp = await client.post(endpoint, headers=headers, json=fb_payload)
                        if resp.status_code == 200:
                            break
                        fb_payload.pop("response_format", None)
                        resp = await client.post(endpoint, headers=headers, json=fb_payload)
                        if resp.status_code == 200:
                            break
                    last_status = resp.status_code
                    last_body = (resp.text or "")[:240]
                    break
                except Exception as exc:
                    last_exc = exc
                    continue

        if resp is None or resp.status_code != 200:
            raise LLMProviderRequestError(
                provider="openai_compatible",
                endpoint=configured_url,
                model=eff_model,
                status_code=last_status,
                response_snippet=last_body,
                cause=last_exc,
            )

        data = resp.json()
        usage_obj = data.get("usage")
        if isinstance(usage_obj, dict):
            p_tok = int(usage_obj.get("prompt_tokens") or 0)
            c_tok = int(usage_obj.get("completion_tokens") or 0)
            t_tok = int(usage_obj.get("total_tokens") or (p_tok + c_tok))
            _provider_token_usage.set(
                TokenUsageMetrics(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=t_tok)
            )
        choices = data.get("choices") or []
        content = choices[0].get("message", {}).get("content", "") if choices else ""
        parsed = _extract_json_data(content)
        if not parsed:
            raise RuntimeError("LLM returned empty or non-JSON content.")
        return parsed

    @staticmethod
    async def _call_gemini(
        system_prompt: str,
        user_text: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        verify_ssl: bool | None = None,
    ) -> Any:
        settings = get_settings()
        eff_verify = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        eff_key = (api_key if api_key is not None else settings.llm_api_key or "").strip()
        if not eff_key or eff_key == "not-needed":
            raise LLMProviderRequestError(
                provider="gemini",
                model=model or "",
                reason_code="missing_api_key",
            )

        raw_model = (model or settings.llm_model or "gemini-2.5-flash").strip().removeprefix("models/")
        if any(bad in raw_model.lower() for bad in ("qwen", "llama", "deepseek", "mistral", "claude", "smolvlm")):
            eff_model = "gemini-2.5-flash"
        else:
            eff_model = raw_model or "gemini-2.5-flash"

        is_crop = _crop_inference_mode.get()
        custom_override = _custom_schema_override.get()
        if custom_override is not None:
            json_tail = str(
                custom_override.get("tail_instruction")
                or "Output strictly valid raw JSON matching the requested schema without markdown fences."
            )
            gemini_schema = custom_override["gemini"]
        else:
            json_tail = (
                "Output strictly valid raw JSON with a single root object starting with 'ocr_text'. "
                "Do not include markdown code fences or extra text."
                if is_crop
                else "Output strictly valid raw JSON with a single root object containing the 'components' array (with 'ocr_text' first in each item). "
                "Do not include markdown code fences or extra text."
            )
            gemini_schema = _build_gemini_crop_schema() if is_crop else _build_gemini_multi_schema()
        combined_prompt = f"{system_prompt}\n\nUser input:\n{user_text}\n{json_tail}"
        b64_img = base64.b64encode(image_bytes).decode("ascii") if image_bytes else None

        async def _generate_content_rest(m_name: str) -> Any:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent"
            parts: list[dict[str, Any]] = [{"text": combined_prompt}]
            if b64_img:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": mime_type,
                            "data": b64_img,
                        }
                    }
                )
            req_body = {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "response_mime_type": "application/json",
                    "response_schema": gemini_schema,
                    "temperature": 0.1,
                },
            }
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=8.0),
                verify=eff_verify,
            ) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": eff_key, "Content-Type": "application/json"},
                    json=req_body,
                )
                if resp.status_code != 200:
                    raise LLMProviderRequestError(
                        provider="gemini",
                        model=m_name,
                        status_code=resp.status_code,
                        response_snippet=(resp.text or "")[:260],
                    )
                result_json = resp.json()

            um = result_json.get("usageMetadata")
            if isinstance(um, dict):
                p_tok = int(um.get("promptTokenCount") or 0)
                c_tok = int(um.get("candidatesTokenCount") or 0) + int(um.get("thoughtsTokenCount") or 0)
                t_tok = int(um.get("totalTokenCount") or (p_tok + c_tok))
                _provider_token_usage.set(
                    TokenUsageMetrics(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=t_tok)
                )

            candidates = result_json.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini ({m_name}) returned no candidates.")
            part_list = candidates[0].get("content", {}).get("parts") or []
            text_out = "".join(
                p.get("text", "") for p in part_list if isinstance(p, dict) and "text" in p
            )
            parsed = _extract_json_data(text_out)
            if not parsed:
                raise RuntimeError(f"Gemini ({m_name}) returned non-JSON text: {text_out[:180]}")
            return parsed

        async def _interactions_rest(m_name: str) -> Any:
            url = "https://generativelanguage.googleapis.com/v1beta/interactions"
            inputs: list[dict[str, Any]] = [{"type": "text", "text": combined_prompt}]
            if b64_img:
                inputs.append({"type": "image", "mime_type": mime_type, "data": b64_img})
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(65.0, connect=8.0),
                verify=eff_verify,
            ) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": eff_key, "Content-Type": "application/json"},
                    json={"model": m_name, "input": inputs},
                )
                if resp.status_code != 200:
                    raise LLMProviderRequestError(
                        provider="gemini",
                        model=m_name,
                        status_code=resp.status_code,
                        response_snippet=(resp.text or "")[:260],
                    )
                result_json = resp.json()

            um = result_json.get("usage") or result_json.get("usageMetadata")
            if isinstance(um, dict):
                p_tok = int(um.get("prompt_tokens") or um.get("input_tokens") or um.get("promptTokenCount") or 0)
                c_tok = int(um.get("completion_tokens") or um.get("output_tokens") or um.get("candidatesTokenCount") or 0)
                t_tok = int(um.get("total_tokens") or um.get("totalTokenCount") or (p_tok + c_tok))
                _provider_token_usage.set(
                    TokenUsageMetrics(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=t_tok)
                )

            raw_text = ""
            for step in result_json.get("steps") or []:
                if isinstance(step, dict) and step.get("type") == "model_output":
                    for part in step.get("content") or []:
                        if isinstance(part, dict) and "text" in part:
                            raw_text += part["text"]
            parsed = _extract_json_data(raw_text)
            if not parsed:
                raise RuntimeError(f"Gemini Interactions API ({m_name}) returned empty JSON.")
            return parsed

        is_interactions_only = any(
            tok in eff_model.lower()
            for tok in ("gemini-3.", "gemini-4", "argon", "carbon", "hydrogen", "neon", "deep-research")
        )
        if is_interactions_only:
            try:
                return await _interactions_rest(eff_model)
            except Exception as inter_exc:
                try:
                    return await _generate_content_rest("gemini-2.5-flash")
                except Exception:
                    raise inter_exc

        try:
            return await _generate_content_rest(eff_model)
        except Exception as gen_exc:
            if "interactions" in str(gen_exc).lower():
                return await _interactions_rest(eff_model)
            raise gen_exc

    @staticmethod
    async def _call_anthropic(
        system_prompt: str,
        user_text: str,
        *,
        model: str | None = None,
        api_key: str | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
        verify_ssl: bool | None = None,
    ) -> Any:
        settings = get_settings()
        eff_verify = _verify_ssl_context.get() if verify_ssl is None else bool(verify_ssl)
        eff_key = (api_key if api_key is not None else settings.llm_api_key or "").strip()
        eff_model = (model or settings.llm_model or "claude-3-5-sonnet-latest").strip()
        if any(bad in eff_model.lower() for bad in ("gemini", "qwen", "llama", "smolvlm")):
            eff_model = "claude-3-5-sonnet-latest"
        if not eff_key or eff_key == "not-needed":
            raise LLMProviderRequestError(
                provider="anthropic",
                model=eff_model,
                reason_code="missing_api_key",
            )

        msg_content: list[dict[str, Any]] = []
        if image_bytes:
            b64_str = base64.b64encode(image_bytes).decode("ascii")
            msg_content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime_type,
                        "data": b64_str,
                    },
                }
            )
        is_crop = _crop_inference_mode.get()
        custom_override = _custom_schema_override.get()
        if custom_override is not None:
            anthropic_tail = str(
                custom_override.get("tail_instruction")
                or "Output strictly valid raw JSON matching the requested schema without markdown fences."
            )
        else:
            anthropic_tail = (
                "Output strictly raw JSON for the cropped component starting with 'ocr_text' and no markdown fences."
                if is_crop
                else "Output strictly raw JSON with a root 'components' array ('ocr_text' first in each item) and no markdown fences."
            )
        msg_content.append(
            {
                "type": "text",
                "text": f"{user_text}\n{anthropic_tail}",
            }
        )

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=8.0),
            verify=eff_verify,
        ) as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": eff_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": eff_model,
                    "max_tokens": 2048,
                    "temperature": 0.1,
                    "system": system_prompt,
                    "messages": [{"role": "user", "content": msg_content}],
                },
            )
            if resp.status_code != 200:
                raise LLMProviderRequestError(
                    provider="anthropic",
                    model=eff_model,
                    status_code=resp.status_code,
                    response_snippet=(resp.text or "")[:260],
                )
            data = resp.json()

        usage_obj = data.get("usage")
        if isinstance(usage_obj, dict):
            p_tok = int(usage_obj.get("input_tokens") or 0)
            c_tok = int(usage_obj.get("output_tokens") or 0)
            _provider_token_usage.set(
                TokenUsageMetrics(prompt_tokens=p_tok, completion_tokens=c_tok, total_tokens=p_tok + c_tok)
            )

        text_blocks = [
            b.get("text", "")
            for b in (data.get("content") or [])
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        parsed = _extract_json_data("\n".join(text_blocks))
        if not parsed:
            raise RuntimeError("Anthropic returned empty JSON output.")
        return parsed

    @staticmethod
    def _heuristic_fallback(
        text: str,
        target_language: Literal["en", "de"],
        *,
        has_image: bool = False,
        plugin_type: str = "electronics",
    ) -> dict[str, Any]:
        """Offline rule-based parser used when no local/cloud LLM endpoint is reachable."""
        from plugins.fasteners.schema import (
            extract_fastener_attributes_from_text,
            infer_fastener_category_slug,
        )

        clean = (text or "").strip()
        de = target_language == "de"
        eff_plugin = (plugin_type or "electronics").strip().lower() or "electronics"
        if eff_plugin == "electronics" and _looks_like_fasteners_text(clean):
            eff_plugin = "fasteners"

        if eff_plugin not in ("electronics", "fasteners", "filament", "literature"):
            from app.services.plugin_service import get_plugin_loader_service

            custom_plugin = get_plugin_loader_service().get_plugin(eff_plugin)
            disp = custom_plugin.display_name if custom_plugin else eff_plugin.title()
            return {
                "components": [
                    {
                        "plugin_type": eff_plugin,
                        "ocr_text": clean[:120],
                        "suggested_name": clean[:80] or (f"{disp} Entwurf" if de else f"{disp} Draft"),
                        "description": (
                            f"{disp} (Offline-Entwurf)"
                            if de
                            else f"{disp} (offline draft)"
                        ),
                        "category_path": [disp],
                        "quantity": 1,
                        "attributes": {},
                        "confidence": 0.6,
                    }
                ]
            }

        if eff_plugin == "fasteners":
            if not clean and has_image:
                return {
                    "components": [
                        {
                            "plugin_type": "fasteners",
                            "ocr_text": "",
                            "suggested_name": "Erfasstes Normteil / Fach" if de else "Captured Fastener / Compartment",
                            "description": (
                                "Aus Foto erfasst (Offline-Entwurf — bitte Gewinde & Füllstand wählen)"
                                if de
                                else "Captured from photo (offline draft — select thread & fill level)"
                            ),
                            "category_slug": "fasteners.screws_bolts",
                            "category_path": (
                                ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen"]
                                if de
                                else ["Fasteners & Hardware", "Screws & Bolts"]
                            ),
                            "fill_level": "FULL",
                            "quantity": 1,
                            "confidence": 0.55,
                        }
                    ]
                }
            segments = [s.strip() for s in re.split(r"[\n;]+", clean) if s.strip()] or [clean]
            fastener_entries: list[dict[str, Any]] = []
            for seg in segments:
                qty_match = re.match(r"^\s*(\d+)\s*(?:[xX×]|pcs|stk\.?)\s+(.+)$", seg, re.IGNORECASE)
                qty = int(qty_match.group(1)) if (qty_match and not has_image) else 1
                seg_body = qty_match.group(2).strip() if qty_match else seg
                f_attrs = extract_fastener_attributes_from_text(seg_body)
                cat_slug = infer_fastener_category_slug(seg_body)
                fill_lvl = "FULL"
                for tok_f, lvl_f in (
                    ("leer", "EMPTY"),
                    ("empty", "EMPTY"),
                    ("niedrig", "LOW"),
                    ("wenig", "LOW"),
                    ("low", "LOW"),
                    ("halb", "MEDIUM"),
                    ("mittel", "MEDIUM"),
                    ("half", "MEDIUM"),
                    ("medium", "MEDIUM"),
                ):
                    if re.search(rf"\b{tok_f}\b", seg_body, re.IGNORECASE):
                        fill_lvl = lvl_f
                        break
                fastener_entries.append(
                    {
                        "plugin_type": "fasteners",
                        "ocr_text": seg_body[:120],
                        "suggested_name": seg_body[:80] or ("Normteil" if de else "Fastener"),
                        "description": (
                            "Normteil / Verbindungselement (Offline-Entwurf)"
                            if de
                            else "Fastener / workshop hardware (offline draft)"
                        ),
                        "category_slug": cat_slug,
                        "category_path": (
                            ["Eisenwaren & Verbindungselemente", "Schrauben & Bolzen"]
                            if de
                            else ["Fasteners & Hardware", "Screws & Bolts"]
                        ),
                        "fill_level": fill_lvl,
                        "quantity": qty,
                        "attributes": f_attrs,
                        **f_attrs,
                        "confidence": 0.7,
                    }
                )
            return {"components": fastener_entries}

        if not clean and has_image:
            return {
                "components": [
                    {
                        "component_class": "other",
                        "suggested_name": "Erfasstes Bauteil" if de else "Captured Component",
                        "description": (
                            "Aus Foto erfasst (Offline-Entwurf — bitte Felder ergänzen)"
                            if de
                            else "Captured from photo (offline draft — please review fields)"
                        ),
                        "category_path": ["Elektronik", "Integrierte Schaltkreise"]
                        if de
                        else ["Electronics", "Integrated Circuits"],
                        "quantity": 1,
                        "confidence": 0.5,
                    }
                ]
            }

        # Support multi-line / comma-separated / semicolon-separated batch text fallback too
        segments = [s.strip() for s in re.split(r"[\n;]+", clean) if s.strip()] or [clean]
        comp_entries: list[dict[str, Any]] = []

        for seg in segments:
            upper = seg.upper()
            qty_match = re.match(r"^\s*(\d+)\s*[xX×]\s+(.+)$", seg)
            qty = int(qty_match.group(1)) if qty_match else 1
            seg_body = qty_match.group(2).strip() if qty_match else seg
            upper_body = seg_body.upper()

            package_match = re.search(
                r"\b(0201|0402|0603|0805|1206|1210|DIP-\d+|SOIC-\d+|SOT-\d+|TO-\d+|QFP-\d+|QFN-\d+|SMD-\d+)\b",
                upper_body,
            )
            package = package_match.group(1) if package_match else None

            voltage_match = re.search(r"\b(\d+(?:[.,]\d+)?\s*V(?:DC|AC)?)\b", seg_body, re.IGNORECASE)
            voltage = voltage_match.group(1).replace(",", ".").replace(" ", "") if voltage_match else None

            val_match = re.search(
                r"\b(\d+(?:[.,]\d+)?\s*(?:pF|nF|uF|µF|mF|mΩ|Ω|Ohm|kΩ|kOhm|MΩ|MOhm|nH|uH|µH|mH))\b",
                seg_body,
                re.IGNORECASE,
            )
            if not val_match:
                val_match = re.search(r"\b(\d+[kKmMrR]\d+|\d+(?:\.\d+)?[kKmM])\b", seg_body)
            value = val_match.group(1) if val_match else None

            mpn_match = re.search(
                r"\b(ESP32-[A-Z0-9-]+|STM32[A-Z0-9]+|ATMEGA[A-Z0-9]+|NE555[A-Z]*|LM\d{3,4}[A-Z]*|TL\d{3}[A-Z]*|L0[678][124][A-Z]*|SN74[A-Z0-9]+|CD40\d{2}[A-Z]*|MC14\d{3}[A-Z]*|74HC\d{2,4}[A-Z]*|1N\d{4}|2N\d{4}[A-Z]*|BC\d{3}[A-Z]*|IRF[A-Z0-9]+)\b",
                upper,
            )
            raw_mpn = mpn_match.group(1) if mpn_match else None
            exp_mpn, exp_mfr = _expand_short_ic_mpn(raw_mpn or "")
            mpn = exp_mpn or raw_mpn

            lower = seg_body.lower()
            if any(k in lower for k in ("resistor", "widerstand", "ohm", "kω", "kohm")) or (
                value and any(u in value.lower() for u in ("ohm", "ω", "k")) and "uf" not in lower and "nf" not in lower
            ):
                cat_path = ["Elektronik", "Widerstände"] if de else ["Electronics", "Resistors"]
                desc = "Widerstand (Offline-Entwurf)" if de else "Resistor component (offline draft)"
                cls_name = "resistor"
            elif any(k in lower for k in ("capacitor", "kondensator", "elko", "mlcc", "nf", "uf", "µf", "pf")):
                cat_path = ["Elektronik", "Kondensatoren"] if de else ["Electronics", "Capacitors"]
                desc = "Kondensator (Offline-Entwurf)" if de else "Capacitor component (offline draft)"
                cls_name = "capacitor"
            elif any(k in lower for k in ("devkit", "arduino", "nodemcu", "pico", "bluepill", "board", "breakout")):
                cat_path = ["Elektronik", "Entwicklungsboards"] if de else ["Electronics", "Development Boards"]
                desc = "Entwicklungsboard / Modul (Offline-Entwurf)" if de else "Development board / module (offline draft)"
                cls_name = "board"
            elif any(k in lower for k in ("esp32", "stm32", "atmega", "rp2040", "mcu")):
                cat_path = ["Elektronik", "Mikrocontroller"] if de else ["Electronics", "Microcontrollers"]
                desc = "Mikrocontroller / Modul (Offline-Entwurf)" if de else "Microcontroller / module (offline draft)"
                cls_name = "ic"
            elif any(k in lower for k in ("mosfet", "transistor", "bjt", "2n", "bc5", "irfz")):
                cat_path = (
                    ["Elektronik", "Halbleiter", "Transistoren"]
                    if de
                    else ["Electronics", "Semiconductors", "Transistors"]
                )
                desc = "Transistor / Halbleiter (Offline-Entwurf)" if de else "Transistor / semiconductor (offline draft)"
                cls_name = "transistor"
            elif any(k in lower for k in ("led", "diode", "1n4")):
                cat_path = (
                    ["Elektronik", "Halbleiter", "Dioden & LEDs"]
                    if de
                    else ["Electronics", "Semiconductors", "Diodes & LEDs"]
                )
                desc = "Diode / LED (Offline-Entwurf)" if de else "Diode / LED (offline draft)"
                cls_name = "diode"
            else:
                cat_path = ["Elektronik", "Integrierte Schaltkreise"] if de else ["Electronics", "Integrated Circuits"]
                desc = seg_body or ("Erfasstes Bauteil" if de else "Captured component")
                cls_name = "ic"

            suggested_name = mpn or seg_body[:80] or ("Erfasstes Bauteil" if de else "Captured Component")
            if value and package and not mpn:
                suggested_name = f"{value} {package}"

            comp_entries.append(
                {
                    "ocr_text": raw_mpn or mpn,
                    "component_class": cls_name,
                    "suggested_name": suggested_name,
                    "description": desc,
                    "category_path": cat_path,
                    "quantity": qty,
                    "mpn": mpn,
                    "manufacturer": exp_mfr,
                    "package": package,
                    "footprint": package,
                    "voltage": voltage,
                    "value": value,
                    "confidence": 0.65,
                }
            )

        return {"components": comp_entries}
