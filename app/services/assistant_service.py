"""Beaker Workshop Assistant Service (Module J — Issue #36).

Cross-domain AI workshop assistant built on Beaker's Dual-Mode LLM layer (`openai_compatible`,
`gemini`, `anthropic`) with native Python tool-calling, strict RBAC checks via `CurrentUserContext`,
unified SQLite FTS5 knowledge retrieval (`wiki`, `guide`, `datasheet`, `book`), optional SearXNG
`web_search` (`WEB_SEARCH_ENABLED=false` default), and non-destructive Controlled Action Tools that
emit HMAC-signed UI confirmation buttons instead of performing unconfirmed writes.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import get_settings
from app.models import (
    AiUsageLog,
    AssistantMessage,
    AssistantThread,
    Item,
    ItemStock,
    RestockStatus,
    StorageLocation,
    TransactionReason,
    User,
    utcnow,
)
from app.services.auth_service import CurrentUserContext
from app.services.eseries_stock_service import ESeriesStockService
from app.services.hardware_service import LocationHardwareService
from app.services.inventory_service import InventoryService
from app.services.llm_service import is_self_app_origin_url
from app.services.mcp_client import McpClientService
from app.services.project_service import ProjectService
from app.services.restock_service import RestockService
from app.services.settings_service import (
    EffectiveLLMConfig,
    SettingsService,
    normalize_llm_base_url,
    resolve_llm_ssl_verify,
)
from app.services.wiki_service import WikiAccessService, WikiIndexService, slugify_wiki_id

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 4
MAX_WEB_SEARCHES_PER_TURN = 3
ACTION_TOKEN_TTL_SECONDS = 3600
WEB_SEARCH_TIMEOUT_SECONDS = 5.0
SYNTHESIS_NUDGE_PROMPT = (
    "Please synthesize a concise final answer from the tool results gathered above. "
    "Do not call any more tools."
)


@dataclass
class AssistantCitation:
    source_type: str  # wiki | guide | datasheet | book | inventory | project | web
    title: str
    url: str = ""
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProposedAssistantAction:
    action_id: str
    action_type: str
    title: str
    description: str
    confirm_token: str
    params_preview: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    executed_at: str | None = None
    result_message: str | None = None
    result_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AssistantReply:
    reply: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    proposed_actions: list[ProposedAssistantAction] = field(default_factory=list)
    citations: list[AssistantCitation] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    status: str = "ok"
    debug_info: dict[str, Any] | None = None
    thread_id: int | None = None
    thinking: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "reply": self.reply,
            "tool_calls": self.tool_calls,
            "proposed_actions": [a.to_dict() for a in self.proposed_actions],
            "citations": [c.to_dict() for c in self.citations],
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
        }
        if self.thread_id is not None:
            out["thread_id"] = self.thread_id
        if self.thinking:
            out["thinking"] = self.thinking
        if self.debug_info:
            out["debug_info"] = self.debug_info
        return out


# Type for test injection: (messages, tool_schemas, tool_executor, llm_cfg) -> (reply_text, prompt_toks, comp_toks)
LLMDriverFn = Callable[
    [
        list[dict[str, Any]],
        list[dict[str, Any]],
        Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        EffectiveLLMConfig,
    ],
    Awaitable[tuple[str, int, int]],
]


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(token: str) -> bytes:
    pad = "=" * ((4 - len(token) % 4) % 4)
    return base64.urlsafe_b64decode((token + pad).encode("ascii"))


class AssistantActionError(ValueError):
    """Raised when a confirmation token is invalid, expired, or fails RBAC validation."""


class AssistantActionConflictError(AssistantActionError):
    """Raised when an assistant action has already been executed."""


class AssistantPermissionError(PermissionError):
    """Raised when the current user lacks permission to confirm an assistant action."""


class AssistantLlmUnreachableError(RuntimeError):
    """Raised when the configured LLM endpoint is unreachable and offline search yields no hits."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "llm_unreachable",
        detail: str = "",
        status_code: int = 503,
        debug_info: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail
        self.status_code = status_code
        self.debug_info = debug_info


class AssistantService:
    """RBAC-enforced tool-calling workshop assistant across inventory, BOMs, FTS5 knowledge, and actions."""

    _llm_driver_override: LLMDriverFn | None = None
    _http_transport_override: httpx.AsyncBaseTransport | None = None

    @classmethod
    def set_test_overrides(
        cls,
        *,
        llm_driver: LLMDriverFn | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cls._llm_driver_override = llm_driver
        cls._http_transport_override = http_transport

    # -------------------------------------------------------- Action Token Signing

    @staticmethod
    def sign_action_token(
        *,
        user_id: int | None,
        action_type: str,
        params: dict[str, Any],
        ttl_seconds: int = ACTION_TOKEN_TTL_SECONDS,
    ) -> str:
        envelope = {
            "uid": int(user_id or 0),
            "act": action_type,
            "prm": params,
            "exp": int(time.time()) + int(ttl_seconds),
            "jti": uuid.uuid4().hex[:12],
        }
        payload_b64 = _b64url_encode(
            json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        secret = get_settings().secret_key.encode("utf-8")
        sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return f"{payload_b64}.{_b64url_encode(sig)}"

    @staticmethod
    def verify_action_token(
        token: str,
        *,
        expected_user_id: int | None,
    ) -> tuple[str, dict[str, Any]]:
        if not token or "." not in token:
            raise AssistantActionError("Invalid confirmation token")
        payload_b64, sig_b64 = token.split(".", 1)
        secret = get_settings().secret_key.encode("utf-8")
        expected_sig = _b64url_encode(
            hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig_b64, expected_sig):
            raise AssistantActionError("Confirmation token signature mismatch")
        try:
            envelope = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise AssistantActionError("Malformed confirmation token") from exc
        if int(envelope.get("exp") or 0) < int(time.time()):
            raise AssistantActionError("Confirmation token has expired")
        if int(envelope.get("uid") or 0) != int(expected_user_id or 0):
            raise AssistantPermissionError("Confirmation token belongs to a different user")
        act = str(envelope.get("act") or "")
        prm = envelope.get("prm")
        if not act or not isinstance(prm, dict):
            raise AssistantActionError("Invalid confirmation token payload")
        return act, prm

    # -------------------------------------------------------- Tool Schema Catalog

    @staticmethod
    def build_tool_declarations(*, include_web_search: bool = False) -> list[dict[str, Any]]:
        """Return provider-neutral JSON Schema declarations for all active Assistant tools."""
        tools: list[dict[str, Any]] = [
            {
                "name": "search_inventory",
                "description": (
                    "Search workshop inventory items (electronics, fasteners, filament, literature) "
                    "by keyword, MPN, value, package, or code and return stock quantities and storage locations."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Search query such as '10k 0805', 'NE555', 'PETG black', 'M3x10', or 'Art of Electronics'.",
                        },
                        "plugin_type": {
                            "type": "string",
                            "description": "Optional domain filter: electronics, fasteners, filament, or literature.",
                        },
                        "low_stock_only": {
                            "type": "boolean",
                            "description": "If true, return only items currently low on stock or flagged for restock.",
                        },
                        "limit": {"type": "integer", "description": "Maximum results (1-25)."},
                    },
                    "required": [],
                },
            },
            {
                "name": "get_location_contents",
                "description": "Inspect a storage location (cabinet, shelf, drawer, bin) by ID, code, or name and list all items stored inside.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location_id": {"type": "integer", "description": "Numeric storage location ID."},
                        "location_query": {
                            "type": "string",
                            "description": "Location code or name (e.g. 'LOC-01', 'Shelf A', 'Drawer 3').",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "check_project_bom",
                "description": "Check Bill-of-Materials (BOM) stock availability and shortages for a workshop project by ID or name.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "integer", "description": "Numeric project ID."},
                        "project_name": {"type": "string", "description": "Project title search string."},
                    },
                    "required": [],
                },
            },
            {
                "name": "search_knowledge",
                "description": (
                    "Search the unified offline SQLite FTS5 knowledge base across cached component datasheets "
                    "('datasheet'), technical e-books ('book'), LMWiki workshop notes ('wiki'), and the Beaker user guide ('guide')."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Full-text search keywords."},
                        "source_type": {
                            "type": "string",
                            "description": "Optional filter: 'datasheet', 'book', 'wiki', or 'guide'. Omit to search all sources simultaneously.",
                        },
                        "limit": {"type": "integer", "description": "Max hits to return (default 6)."},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "get_beaker_help",
                "description": "Look up official Beaker app workflows and documentation from docs/user_guide_{en,de}.md.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "topic": {
                            "type": "string",
                            "description": "Help topic such as 'QR scanning', 'Pick-by-Light', 'BOM import', 'Kiosk PIN', 'LMWiki', or 'capture'.",
                        }
                    },
                    "required": ["topic"],
                },
            },
            {
                "name": "find_matching_parts_for_spec",
                "description": (
                    "Stock-aware component matcher: given a component type (resistor, capacitor, regulator, mosfet, ic, etc.), "
                    "target engineering value (e.g. '4.7k', '100nF', '3.3V'), and optional package ('0805', 'DIP-8', 'SOT-23'), "
                    "find matching or nearest E-series parts currently in stock."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "component_type": {
                            "type": "string",
                            "description": "Component category, e.g. 'resistor', 'capacitor', 'regulator', 'ic', 'mosfet', 'led'.",
                        },
                        "target_value": {
                            "type": "string",
                            "description": "Desired engineering value such as '4.7k', '4k7', '100nF', '3.3V'.",
                        },
                        "package": {
                            "type": "string",
                            "description": "Optional package/footprint filter such as '0805', '0603', 'THT', 'SOIC-8'.",
                        },
                        "tolerance_pct": {
                            "type": "number",
                            "description": "Allowed relative value tolerance in percent (default 5.0).",
                        },
                    },
                    "required": ["component_type"],
                },
            },
            {
                "name": "trigger_pick_by_light",
                "description": (
                    "Propose illuminating a Pick-by-Light smart shelf bin for `location_id`. "
                    "Creates a confirmation button in chat; does not trigger LEDs until the user clicks Confirm."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "location_id": {"type": "integer", "description": "Storage location ID to illuminate."}
                    },
                    "required": ["location_id"],
                },
            },
            {
                "name": "add_to_restock_list",
                "description": (
                    "Propose flagging an inventory item (`item_id`) on the Restock / Shopping List with desired quantity `qty`. "
                    "Creates a confirmation button in chat; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "integer", "description": "Inventory item ID."},
                        "qty": {"type": "number", "description": "Suggested order quantity."},
                        "note": {"type": "string", "description": "Optional restock reason/note."},
                    },
                    "required": ["item_id", "qty"],
                },
            },
            {
                "name": "create_project_draft",
                "description": (
                    "Propose creating a new planning Project draft with initial BOM items. "
                    "Creates a confirmation button in chat; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Project title."},
                        "description": {"type": "string", "description": "Optional short project summary."},
                        "items": {
                            "type": "array",
                            "description": "List of BOM entries: `{item_id, qty, notes}`.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "item_id": {"type": "integer"},
                                    "qty": {"type": "number"},
                                    "notes": {"type": "string"},
                                },
                                "required": ["item_id"],
                            },
                        },
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "propose_wiki_page",
                "description": (
                    "Propose creating or updating an LMWiki Markdown workshop note (`slug`, `title`, `markdown_content`, `linked_item_ids`). "
                    "Creates a confirmation button in chat; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "slug": {"type": "string", "description": "URL-safe wiki slug, e.g. 'ne555-astable-notes'."},
                        "title": {"type": "string", "description": "Human-readable wiki note title."},
                        "markdown_content": {
                            "type": "string",
                            "description": "Markdown body (supports [[item:<id>]] and [[loc:<id>]] wikilinks).",
                        },
                        "linked_item_ids": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "Optional list of linked inventory item IDs.",
                        },
                    },
                    "required": ["slug", "title", "markdown_content"],
                },
            },
            {
                "name": "propose_create_item",
                "description": (
                    "Propose creating a new inventory item/component via InventoryService. "
                    "Creates a confirmation card in chat; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Component or item name."},
                        "description": {"type": "string", "description": "Optional short description."},
                        "plugin_type": {
                            "type": "string",
                            "description": "Domain plugin type (default 'electronics').",
                        },
                        "category_path": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional category hierarchy, e.g. ['Passives', 'Resistors'].",
                        },
                        "unit": {"type": "string", "description": "Unit of measure (default 'pcs')."},
                        "min_quantity": {"type": "number", "description": "Minimum stock threshold (default 0)."},
                        "initial_quantity": {"type": "number", "description": "Initial stock quantity (default 0)."},
                        "storage_location_id": {
                            "type": "integer",
                            "description": "Optional storage location ID for initial stock.",
                        },
                        "attributes": {
                            "type": "object",
                            "description": "Optional domain-specific attributes (e.g. package, resistance_ohm).",
                        },
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "propose_update_item",
                "description": (
                    "Propose updating fields on an existing inventory item (`item_id`) via InventoryService. "
                    "Creates a confirmation card with a diff preview in chat; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "integer", "description": "Existing inventory item ID."},
                        "name": {"type": "string", "description": "Updated item name."},
                        "description": {"type": "string", "description": "Updated description."},
                        "unit": {"type": "string", "description": "Updated unit of measure."},
                        "min_quantity": {"type": "number", "description": "Updated minimum stock threshold."},
                        "category_path": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Updated category hierarchy.",
                        },
                        "attributes": {
                            "type": "object",
                            "description": "Updated domain-specific attributes.",
                        },
                    },
                    "required": ["item_id"],
                },
            },
            {
                "name": "propose_adjust_stock",
                "description": (
                    "Propose adjusting stock quantity (`delta` or `set_quantity`) for an item at a storage location. "
                    "Creates a confirmation card with old/new quantity preview; never writes without user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "integer", "description": "Inventory item ID."},
                        "storage_location_id": {"type": "integer", "description": "Storage location ID."},
                        "delta": {"type": "number", "description": "Relative stock change (e.g. +10 or -2)."},
                        "set_quantity": {"type": "number", "description": "Absolute target quantity (overrides delta)."},
                        "reason": {
                            "type": "string",
                            "description": "Reason: usage, restock, correction, project, damaged, or initial.",
                        },
                        "note": {"type": "string", "description": "Optional transaction note."},
                    },
                    "required": ["item_id", "storage_location_id"],
                },
            },
            {
                "name": "propose_send_message",
                "description": (
                    "Propose sending an email or webhook/push notification to a recipient. "
                    "Creates a confirmation card in chat; never sends without explicit user confirmation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "recipient_name": {
                            "type": "string",
                            "description": "Display name of the recipient.",
                        },
                        "recipient_address": {
                            "type": "string",
                            "description": "Email address (for channel='email') or optional target label (for channel='webhook').",
                        },
                        "subject": {
                            "type": "string",
                            "description": "Message subject or title.",
                        },
                        "body": {
                            "type": "string",
                            "description": "Plain-text message body.",
                        },
                        "channel": {
                            "type": "string",
                            "enum": ["email", "webhook"],
                            "description": "Delivery channel: 'email' (SMTP) or 'webhook' (Push/Webhook).",
                        },
                    },
                    "required": ["recipient_name", "recipient_address", "subject", "body", "channel"],
                },
            },
        ]

        if include_web_search:
            tools.append(
                {
                    "name": "web_search",
                    "description": "Search the web via the configured SearXNG instance for external part specs or reference info.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Web search query."},
                            "limit": {"type": "integer", "description": "Max results (1-8)."},
                        },
                        "required": ["query"],
                    },
                }
            )
        return tools

    # -------------------------------------------------------- Tool Implementations

    @classmethod
    async def execute_tool(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        tool_name: str,
        raw_args: dict[str, Any] | None,
        *,
        locale: str = "en",
        proposed_actions_sink: list[ProposedAssistantAction] | None = None,
        citations_sink: list[AssistantCitation] | None = None,
    ) -> dict[str, Any]:
        """Execute a single RBAC-guarded read or action-proposal tool."""
        args = raw_args if isinstance(raw_args, dict) else {}
        actions_out = proposed_actions_sink if proposed_actions_sink is not None else []
        cites_out = citations_sink if citations_sink is not None else []

        def _add_cite(source_type: str, title: str, url: str = "", snippet: str = "") -> None:
            if not any(c.url == url and c.title == title for c in cites_out):
                cites_out.append(
                    AssistantCitation(
                        source_type=source_type,
                        title=title[:160],
                        url=url,
                        snippet=snippet[:220],
                    )
                )

        # ---- 1. search_inventory
        if tool_name == "search_inventory":
            if not current_user.has_permission("item:read"):
                return {"ok": False, "error": "permission_denied", "required_permission": "item:read"}
            q = str(args.get("query") or "").strip()
            dom = str(args.get("plugin_type") or "").strip().lower() or None
            low_only = bool(args.get("low_stock_only", False))
            lim = max(1, min(int(args.get("limit") or 12), 25))
            summaries = await InventoryService.search_items(
                session, query=q, plugin_type=dom, locale=locale
            )
            hw_cfg = await LocationHardwareService.get_effective_config(session)
            items_out: list[dict[str, Any]] = []
            for s in summaries:
                if not current_user.can_access_plugin(s.item.plugin_type):
                    continue
                if low_only and not s.is_low_stock:
                    continue
                locs = []
                for st, loc, crumb in s.stocks:
                    has_pbl = LocationHardwareService.resolve_target(loc, hw_cfg) is not None
                    locs.append(
                        {
                            "location_id": loc.id,
                            "code": loc.code or "",
                            "name": loc.name,
                            "breadcrumb": crumb,
                            "quantity": st.quantity,
                            "has_pick_by_light": has_pbl,
                        }
                    )
                items_out.append(
                    {
                        "item_id": s.item.id,
                        "code": s.item.code or f"ITM-{s.item.id}",
                        "name": s.item.name,
                        "plugin_type": s.item.plugin_type,
                        "category": s.category_path,
                        "total_quantity": s.total_quantity,
                        "unit": s.item.unit,
                        "is_low_stock": s.is_low_stock,
                        "restock_status": s.item.restock_status.value,
                        "attributes": s.item.attributes or {},
                        "locations": locs,
                    }
                )
                _add_cite("inventory", f"{s.item.name} ({s.total_quantity:g} {s.item.unit})", f"/items/{s.item.id}")
                if len(items_out) >= lim:
                    break
            return {"ok": True, "count": len(items_out), "items": items_out}

        # ---- 2. get_location_contents
        if tool_name == "get_location_contents":
            if not current_user.has_permission("item:read"):
                return {"ok": False, "error": "permission_denied", "required_permission": "item:read"}
            loc_id = args.get("location_id")
            loc_q = str(args.get("location_query") or "").strip()
            target_loc: StorageLocation | None = None
            all_locs = await InventoryService.list_locations(session)
            if loc_id is not None:
                try:
                    target_loc = await InventoryService.get_location(session, int(loc_id))
                except (TypeError, ValueError):
                    target_loc = None
            if target_loc is None and loc_q:
                low_q = loc_q.lower()
                for cand in all_locs:
                    if (cand.code or "").lower() == low_q or cand.name.lower() == low_q:
                        target_loc = cand
                        break
                if target_loc is None:
                    for cand in all_locs:
                        if low_q in cand.name.lower() or low_q in (cand.code or "").lower():
                            target_loc = cand
                            break
            if target_loc is None or target_loc.id is None:
                return {"ok": False, "error": "location_not_found"}

            crumbs = await InventoryService.build_location_breadcrumbs(session)
            hw_cfg = await LocationHardwareService.get_effective_config(session)
            has_pbl = LocationHardwareService.resolve_target(target_loc, hw_cfg) is not None
            children = [
                {"location_id": c.id, "code": c.code or "", "name": c.name}
                for c in all_locs
                if c.parent_id == target_loc.id
            ]
            summaries = await InventoryService.search_items(
                session, location_id=target_loc.id, locale=locale
            )
            contents = []
            for s in summaries:
                if not current_user.can_access_plugin(s.item.plugin_type):
                    continue
                qty_here = sum(
                    float(st.quantity or 0.0)
                    for st, l_obj, _ in s.stocks
                    if l_obj.id == target_loc.id
                )
                contents.append(
                    {
                        "item_id": s.item.id,
                        "code": s.item.code or "",
                        "name": s.item.name,
                        "plugin_type": s.item.plugin_type,
                        "quantity_in_location": qty_here,
                        "unit": s.item.unit,
                    }
                )
            _add_cite("inventory", crumbs.get(target_loc.id, target_loc.name), f"/locations/{target_loc.id}")
            return {
                "ok": True,
                "location": {
                    "location_id": target_loc.id,
                    "code": target_loc.code or "",
                    "name": target_loc.name,
                    "breadcrumb": crumbs.get(target_loc.id, target_loc.name),
                    "hierarchy_type": target_loc.hierarchy_type.value,
                    "has_pick_by_light": has_pbl,
                    "children": children,
                    "items": contents,
                },
            }

        # ---- 3. check_project_bom
        if tool_name == "check_project_bom":
            if not current_user.has_any_permission(
                "project:use", "project:read", "project:read_public"
            ):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "project:use",
                }
            proj_id = args.get("project_id")
            proj_name = str(args.get("project_name") or "").strip().lower()
            visible = await ProjectService.list_visible_projects(session, current_user)
            target_proj = None
            if proj_id is not None:
                try:
                    pid = int(proj_id)
                    target_proj = next((p for p in visible if p.id == pid), None)
                except (TypeError, ValueError):
                    target_proj = None
            if target_proj is None and proj_name:
                target_proj = next(
                    (p for p in visible if p.name.lower() == proj_name),
                    None,
                ) or next((p for p in visible if proj_name in p.name.lower()), None)
            if target_proj is None or target_proj.id is None:
                return {
                    "ok": False,
                    "error": "project_not_found_or_forbidden",
                    "visible_projects": [{"project_id": p.id, "name": p.name} for p in visible[:10]],
                }
            if not await ProjectService.can_view_project(session, target_proj, current_user):
                return {"ok": False, "error": "permission_denied"}

            avail = await ProjectService.compute_availability(session, target_proj.id)
            if avail is None:
                return {"ok": False, "error": "project_not_found"}
            lines = []
            for ln in avail.lines:
                lines.append(
                    {
                        "item_id": ln.item.id,
                        "code": ln.item.code or "",
                        "name": ln.item.name,
                        "required_quantity": ln.required,
                        "available_quantity": ln.available,
                        "shortage_quantity": ln.shortage,
                        "unit": ln.item.unit,
                        "is_available": ln.shortage <= 0,
                        "location_ids": ln.location_ids,
                    }
                )
            _add_cite("project", f"Project: {target_proj.name}", f"/projects/{target_proj.id}")
            return {
                "ok": True,
                "project_id": target_proj.id,
                "name": target_proj.name,
                "status": target_proj.status.value,
                "all_available": len(avail.shortage_lines) == 0,
                "shortage_count": len(avail.shortage_lines),
                "lines": lines,
            }

        # ---- 4. search_knowledge
        if tool_name == "search_knowledge":
            q = str(args.get("query") or "").strip()
            s_type = args.get("source_type")
            lim = max(1, min(int(args.get("limit") or 6), 20))
            await WikiIndexService.sync_all(session)
            hits = await WikiIndexService.search_knowledge(
                session,
                q,
                source_type=str(s_type).strip() if s_type else None,
                limit=lim,
                current_user=current_user,
            )
            out_hits = []
            for h in hits:
                pub_source = "guide" if h.source_type == "user_guide" else h.source_type
                plain_snip = re.sub(r"</?mark>", "", str(h.snippet_html)).strip()
                out_hits.append(
                    {
                        "doc_id": h.doc_id,
                        "source_type": pub_source,
                        "slug": h.slug,
                        "title": h.title,
                        "url": h.url,
                        "tags": list(h.tags),
                        "section": h.section_title or "",
                        "snippet": plain_snip,
                    }
                )
                _add_cite(pub_source, h.title, h.url, plain_snip)
            return {"ok": True, "count": len(out_hits), "hits": out_hits}

        # ---- 5. get_beaker_help
        if tool_name == "get_beaker_help":
            from app.services.help_service import HelpService

            topic = str(args.get("topic") or "").strip()
            await HelpService.sync_static_guides_incremental(session, force=False)
            guide_slug = HelpService.default_guide_slug(locale)
            suggestions = await HelpService.get_guide_fallback_suggestions(
                session, query=topic, locale=locale, limit=4
            )
            doc = HelpService.read_static_guide(guide_slug) or HelpService.read_static_guide(
                "user_guide_en"
            )
            sections_out = []
            for sug in suggestions:
                plain = re.sub(r"<[^>]+>", "", str(sug.snippet_html or sug.excerpt or "")).strip()
                url = f"/help/{sug.guide_slug}" + (f"#{sug.anchor}" if sug.anchor else "")
                sections_out.append(
                    {
                        "guide_slug": sug.guide_slug,
                        "section_title": sug.title,
                        "url": url,
                        "excerpt": plain,
                    }
                )
                _add_cite("guide", f"{sug.guide_title} — {sug.title}", url, plain)
            full_overview = (doc.body[:3500] if doc else "") if not sections_out else ""
            return {
                "ok": True,
                "guide_slug": doc.slug if doc else guide_slug,
                "sections": sections_out,
                "guide_excerpt": full_overview,
            }

        # ---- 6. find_matching_parts_for_spec
        if tool_name == "find_matching_parts_for_spec":
            if not current_user.has_permission("item:read") or not current_user.can_access_plugin(
                "electronics"
            ):
                return {"ok": False, "error": "permission_denied", "required_permission": "item:read"}
            comp_type = str(args.get("component_type") or "").strip().lower()
            target_raw = str(args.get("target_value") or "").strip()
            pkg_filter = str(args.get("package") or "").strip().lower()
            try:
                tol_pct = max(0.5, min(float(args.get("tolerance_pct") or 5.0), 50.0))
            except (TypeError, ValueError):
                tol_pct = 5.0

            if comp_type in ("resistor", "resistors", "widerstand", "capacitor", "capacitors", "kondensator"):
                kind = "resistor" if comp_type.startswith(("res", "wid")) else "capacitor"
                parse_kind = "resistance" if kind == "resistor" else "capacitance"
                stock_passives = await ESeriesStockService.list_in_stock_passives(session, kind)
                if pkg_filter:
                    stock_passives = [
                        p for p in stock_passives if pkg_filter in (p.package or "").lower()
                    ]
                target_num = (
                    ESeriesStockService.parse_engineering_value(target_raw, kind=parse_kind)
                    if target_raw
                    else None
                )
                if target_num and target_num > 0:
                    nearest_e24 = ESeriesStockService.nearest_eseries(target_num, "E24")
                    exact_hits = ESeriesStockService.find_matching_stock(
                        stock_passives, target_num, rel_tolerance=tol_pct / 100.0
                    )
                    alternatives = sorted(
                        stock_passives,
                        key=lambda p: abs(p.value_num - target_num) / target_num,
                    )[:5]
                    fmt_fn = (
                        ESeriesStockService.format_ohms
                        if kind == "resistor"
                        else ESeriesStockService.format_farads
                    )
                    for h in exact_hits[:4]:
                        _add_cite(
                            "inventory",
                            f"{h.name} ({h.total_quantity:g} {h.unit} @ {h.location_name})",
                            f"/items/{h.item_id}",
                        )
                    return {
                        "ok": True,
                        "component_type": kind,
                        "target_formatted": fmt_fn(target_num),
                        "nearest_e24": fmt_fn(nearest_e24),
                        "exact_matches": [m.to_dict() for m in exact_hits[:8]],
                        "nearest_in_stock_alternatives": [a.to_dict() for a in alternatives],
                    }
                return {
                    "ok": True,
                    "component_type": kind,
                    "in_stock_items": [p.to_dict() for p in stock_passives[:12]],
                }

            # Non-passive electronics search (ICs, regulators, MOSFETs, diodes, sensors)
            q_parts = [p for p in (comp_type, target_raw, pkg_filter) if p]
            summaries = await InventoryService.search_items(
                session, query="type:electronics " + " ".join(q_parts), locale=locale
            )
            in_stock = [s for s in summaries if s.total_quantity > 0] + [
                s for s in summaries if s.total_quantity <= 0
            ]
            out = []
            for s in in_stock[:10]:
                out.append(
                    {
                        "item_id": s.item.id,
                        "code": s.item.code or "",
                        "name": s.item.name,
                        "total_quantity": s.total_quantity,
                        "unit": s.item.unit,
                        "attributes": s.item.attributes or {},
                        "locations": [crumb or loc.name for _, loc, crumb in s.stocks],
                    }
                )
                _add_cite("inventory", s.item.name, f"/items/{s.item.id}")
            return {"ok": True, "component_type": comp_type, "matches": out}

        # ---- 7. Optional web_search (SearXNG opt-in)
        if tool_name == "web_search":
            a_cfg = await SettingsService.get_effective_assistant_config(session)
            if not a_cfg.web_search_enabled:
                return {"ok": False, "error": "web_search_disabled"}
            if not a_cfg.searxng_url:
                return {"ok": False, "error": "searxng_url_not_configured"}
            q = str(args.get("query") or "").strip()
            lim = max(1, min(int(args.get("limit") or 5), 8))
            if not q:
                return {"ok": False, "error": "empty_query"}
            try:
                llm_cfg_ws = await SettingsService.get_effective_llm_config(session)
                eff_ws_verify = resolve_llm_ssl_verify(llm_cfg_ws.verify_ssl, a_cfg.searxng_url)
                async with httpx.AsyncClient(
                    timeout=WEB_SEARCH_TIMEOUT_SECONDS,
                    verify=eff_ws_verify,
                    transport=cls._http_transport_override,
                ) as client:
                    resp = await client.get(
                        f"{a_cfg.searxng_url}/search",
                        params={"q": q, "format": "json"},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
            except Exception as exc:
                return {"ok": False, "error": f"web_search_failed: {exc}"}
            results = []
            for r in (payload.get("results") or [])[:lim]:
                if not isinstance(r, dict):
                    continue
                title = str(r.get("title") or "").strip()
                url = str(r.get("url") or "").strip()
                content = str(r.get("content") or "").strip()
                results.append({"title": title, "url": url, "snippet": content[:280]})
                if url:
                    _add_cite("web", title or url, url, content)
            return {"ok": True, "count": len(results), "results": results}

        # =====================================================================
        # Controlled Action Tools (PROPOSAL ONLY — never execute writes directly)
        # =====================================================================

        # ---- 8. trigger_pick_by_light
        if tool_name == "trigger_pick_by_light":
            if not current_user.has_permission("hardware:trigger"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "hardware:trigger",
                }
            try:
                loc_id = int(args.get("location_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_location_id"}
            loc = await InventoryService.get_location(session, loc_id)
            if loc is None or loc.id is None:
                return {"ok": False, "error": "location_not_found"}

            params = {"location_id": loc.id}
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="trigger_pick_by_light",
                params=params,
            )
            action = ProposedAssistantAction(
                action_id=f"act-{uuid.uuid4().hex[:8]}",
                action_type="trigger_pick_by_light",
                title=f"Illuminate Shelf Bin: {loc.name}",
                description=f"Trigger Pick-by-Light LED indicator for {loc.name} ({loc.code or f'ID #{loc.id}'}).",
                confirm_token=token,
                params_preview={"location_id": loc.id, "location_name": loc.name},
            )
            actions_out.append(action)
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared Pick-by-Light confirmation button for '{loc.name}'. Ask the user to confirm in chat.",
            }

        # ---- 9. add_to_restock_list
        if tool_name == "add_to_restock_list":
            if not current_user.has_permission("restock:manage"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "restock:manage",
                }
            try:
                item_id = int(args.get("item_id"))  # type: ignore[arg-type]
                qty = max(1.0, float(args.get("qty") or 1.0))
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_item_or_qty"}
            item = await session.get(Item, item_id)
            if item is None or item.id is None:
                return {"ok": False, "error": "item_not_found"}
            if not current_user.can_access_plugin(item.plugin_type):
                return {"ok": False, "error": "plugin_access_denied"}
            note = str(args.get("note") or "").strip()[:200]
            params = {"item_id": item.id, "qty": qty, "note": note}
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="add_to_restock_list",
                params=params,
            )
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="add_to_restock_list",
                    title=f"Add to Restock List: {item.name}",
                    description=f"Flag {item.name} ({item.code or f'#{item.id}'}) as NEEDED for {qty:g} {item.unit}.",
                    confirm_token=token,
                    params_preview={"item_id": item.id, "item_name": item.name, "qty": qty, "unit": item.unit},
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared Restock confirmation button for '{item.name}' ({qty:g} {item.unit}).",
            }

        # ---- 10. create_project_draft
        if tool_name == "create_project_draft":
            if not current_user.has_permission("project:use"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "project:use",
                }
            name = str(args.get("name") or "").strip()[:150]
            if not name:
                return {"ok": False, "error": "project_name_required"}
            description = str(args.get("description") or "").strip()[:500]
            raw_items = args.get("items") if isinstance(args.get("items"), list) else []
            resolved_bom: list[dict[str, Any]] = []
            for entry in raw_items[:40]:
                if not isinstance(entry, dict):
                    continue
                try:
                    iid = int(entry.get("item_id"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                it = await session.get(Item, iid)
                if it is None or it.id is None or not current_user.can_access_plugin(it.plugin_type):
                    continue
                try:
                    req_qty = max(1.0, float(entry.get("qty") or entry.get("required_quantity") or 1.0))
                except (TypeError, ValueError):
                    req_qty = 1.0
                resolved_bom.append(
                    {
                        "item_id": it.id,
                        "item_name": it.name,
                        "qty": req_qty,
                        "notes": str(entry.get("notes") or "").strip()[:160],
                    }
                )
            params = {"name": name, "description": description, "items": resolved_bom}
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="create_project_draft",
                params=params,
            )
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="create_project_draft",
                    title=f"Create Project Draft: {name}",
                    description=f"Create planning project '{name}' with {len(resolved_bom)} BOM component(s).",
                    confirm_token=token,
                    params_preview={"name": name, "bom_count": len(resolved_bom), "items": resolved_bom},
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared Project Draft confirmation button for '{name}' ({len(resolved_bom)} BOM items).",
            }

        # ---- 11. propose_wiki_page
        if tool_name == "propose_wiki_page":
            if not current_user.has_permission("wiki:write"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "wiki:write",
                }
            title = str(args.get("title") or "").strip()[:200]
            raw_slug = str(args.get("slug") or title).strip()
            md_body = str(args.get("markdown_content") or "").strip()
            if not title or not md_body:
                return {"ok": False, "error": "title_and_markdown_content_required"}
            linked_ids: list[int] = []
            for raw_id in args.get("linked_item_ids") or []:
                try:
                    linked_ids.append(int(raw_id))
                except (TypeError, ValueError):
                    continue
            safe_slug = slugify_wiki_id(raw_slug, fallback="workshop-note")
            # Validate draft via WikiIndexService without persisting (`commit_immediately=False`)
            await WikiIndexService.propose_wiki_page(
                session,
                title=title,
                body=md_body,
                linked_item_ids=linked_ids,
                commit_immediately=False,
            )
            params = {
                "slug": safe_slug,
                "title": title,
                "markdown_content": md_body[:20000],
                "linked_item_ids": linked_ids,
            }
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="propose_wiki_page",
                params=params,
            )
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="propose_wiki_page",
                    title=f"Save LMWiki Note: {title}",
                    description=f"Create/update wiki page [[{safe_slug}]] ({len(md_body)} chars).",
                    confirm_token=token,
                    params_preview={
                        "slug": safe_slug,
                        "title": title,
                        "preview": md_body[:240],
                        "linked_item_ids": linked_ids,
                    },
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared LMWiki draft confirmation button for '[[{safe_slug}]]'.",
            }

        # ---- 12. propose_create_item
        if tool_name == "propose_create_item":
            if not current_user.has_permission("item:create"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "item:create",
                }
            name = str(args.get("name") or "").strip()[:200]
            if not name:
                return {"ok": False, "error": "item_name_required"}
            plugin_type = str(args.get("plugin_type") or "electronics").strip().lower() or "electronics"
            if not current_user.can_access_plugin(plugin_type):
                return {"ok": False, "error": "plugin_access_denied"}
            description = str(args.get("description") or "").strip()[:1000] or None
            unit = str(args.get("unit") or "pcs").strip()[:32] or "pcs"
            try:
                min_qty = max(0.0, float(args.get("min_quantity") or 0.0))
                init_qty = max(0.0, float(args.get("initial_quantity") or 0.0))
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_quantity"}
            loc_id: int | None = None
            loc_name = ""
            if args.get("storage_location_id") is not None:
                try:
                    loc_id = int(args.get("storage_location_id"))  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return {"ok": False, "error": "invalid_location_id"}
                loc = await InventoryService.get_location(session, loc_id)
                if loc is None:
                    return {"ok": False, "error": "location_not_found"}
                loc_name = loc.name
            raw_cat = args.get("category_path")
            cat_path = [str(p).strip()[:80] for p in raw_cat if str(p).strip()] if isinstance(raw_cat, list) else None
            attrs = args.get("attributes") if isinstance(args.get("attributes"), dict) else None

            params = {
                "name": name,
                "description": description,
                "plugin_type": plugin_type,
                "category_path": cat_path,
                "unit": unit,
                "min_quantity": min_qty,
                "initial_quantity": init_qty,
                "storage_location_id": loc_id,
                "attributes": attrs,
            }
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="propose_create_item",
                params=params,
            )
            diff_rows = [
                {"field": "Name", "old": "—", "new": name},
                {"field": "Qty", "old": "0", "new": f"{init_qty:g} {unit}"},
            ]
            if loc_name:
                diff_rows.append({"field": "Location", "old": "—", "new": loc_name})
            if cat_path:
                diff_rows.append({"field": "Category", "old": "—", "new": " / ".join(cat_path)})
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="propose_create_item",
                    title=f"Create Item: {name}",
                    description=f"Create '{name}' ({init_qty:g} {unit}, plugin: {plugin_type}).",
                    confirm_token=token,
                    params_preview={
                        "name": name,
                        "plugin_type": plugin_type,
                        "unit": unit,
                        "initial_quantity": init_qty,
                        "storage_location_name": loc_name,
                        "diff": diff_rows,
                    },
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared confirmation card to create item '{name}'.",
            }

        # ---- 13. propose_update_item
        if tool_name == "propose_update_item":
            if not current_user.has_permission("item:update"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "item:update",
                }
            try:
                item_id = int(args.get("item_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_item_id"}
            item = await session.get(Item, item_id)
            if item is None or item.id is None:
                return {"ok": False, "error": "item_not_found"}
            if not current_user.can_access_plugin(item.plugin_type):
                return {"ok": False, "error": "plugin_access_denied"}

            new_name = str(args["name"]).strip()[:200] if args.get("name") is not None else item.name
            if not new_name:
                return {"ok": False, "error": "item_name_required"}
            new_desc = (
                (str(args["description"]).strip()[:1000] or None)
                if "description" in args
                else item.description
            )
            new_unit = (
                (str(args["unit"]).strip()[:32] or item.unit)
                if args.get("unit") is not None
                else item.unit
            )
            try:
                new_min_qty = (
                    max(0.0, float(args["min_quantity"]))
                    if args.get("min_quantity") is not None
                    else float(item.min_quantity or 0.0)
                )
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_quantity"}
            raw_cat = args.get("category_path")
            cat_path = (
                [str(p).strip()[:80] for p in raw_cat if str(p).strip()]
                if isinstance(raw_cat, list)
                else None
            )
            attrs = args.get("attributes") if isinstance(args.get("attributes"), dict) else None

            diff_rows: list[dict[str, str]] = []
            if new_name != item.name:
                diff_rows.append({"field": "Name", "old": item.name, "new": new_name})
            if new_desc != item.description:
                diff_rows.append({"field": "Description", "old": item.description or "—", "new": new_desc or "—"})
            if new_unit != item.unit:
                diff_rows.append({"field": "Unit", "old": item.unit, "new": new_unit})
            if new_min_qty != float(item.min_quantity or 0.0):
                diff_rows.append({"field": "Min Qty", "old": f"{float(item.min_quantity or 0.0):g}", "new": f"{new_min_qty:g}"})
            if cat_path is not None:
                diff_rows.append({"field": "Category", "old": "current", "new": " / ".join(cat_path) or "—"})
            if attrs is not None:
                diff_rows.append({"field": "Attributes", "old": "current", "new": f"{len(attrs)} field(s)"})

            params = {
                "item_id": item.id,
                "name": new_name,
                "description": new_desc,
                "unit": new_unit,
                "min_quantity": new_min_qty,
                "category_path": cat_path,
                "attributes": attrs,
            }
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="propose_update_item",
                params=params,
            )
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="propose_update_item",
                    title=f"Update Item: {item.name}",
                    description=f"Update #{item.id} ({item.name}) with {len(diff_rows) or 1} change(s).",
                    confirm_token=token,
                    params_preview={"item_id": item.id, "diff": diff_rows},
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared update confirmation card for '{item.name}'.",
            }

        # ---- 14. propose_adjust_stock
        if tool_name == "propose_adjust_stock":
            if not current_user.has_permission("stock:adjust"):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": "stock:adjust",
                }
            try:
                item_id = int(args.get("item_id"))  # type: ignore[arg-type]
                loc_id = int(args.get("storage_location_id"))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_item_or_location_id"}

            item = await session.get(Item, item_id)
            if item is None or item.id is None:
                return {"ok": False, "error": "item_not_found"}
            if not current_user.can_access_plugin(item.plugin_type):
                return {"ok": False, "error": "plugin_access_denied"}
            loc = await InventoryService.get_location(session, loc_id)
            if loc is None or loc.id is None:
                return {"ok": False, "error": "location_not_found"}

            set_qty: float | None = None
            delta = 0.0
            try:
                if args.get("set_quantity") is not None:
                    set_qty = max(0.0, float(args.get("set_quantity")))  # type: ignore[arg-type]
                elif args.get("delta") is not None:
                    delta = float(args.get("delta"))  # type: ignore[arg-type]
                else:
                    return {"ok": False, "error": "delta_or_set_quantity_required"}
            except (TypeError, ValueError):
                return {"ok": False, "error": "invalid_quantity"}

            raw_reason = str(args.get("reason") or "usage").strip().lower()
            valid_reasons = {r.value for r in TransactionReason}
            reason_val = raw_reason if raw_reason in valid_reasons else TransactionReason.USAGE.value
            note = str(args.get("note") or "").strip()[:300] or None

            stock_stmt = select(ItemStock).where(
                ItemStock.item_id == item.id,
                ItemStock.storage_location_id == loc.id,
            )
            existing_stock = (await session.execute(stock_stmt)).scalar_one_or_none()
            old_qty = float(existing_stock.quantity) if existing_stock is not None else 0.0
            new_qty = set_qty if set_qty is not None else max(0.0, old_qty + delta)

            params = {
                "item_id": item.id,
                "storage_location_id": loc.id,
                "delta": delta,
                "set_quantity": set_qty,
                "reason": reason_val,
                "note": note,
            }
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="propose_adjust_stock",
                params=params,
            )
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="propose_adjust_stock",
                    title=f"Adjust Stock: {item.name}",
                    description=f"At {loc.name}: {old_qty:g} → {new_qty:g} {item.unit} ({reason_val}).",
                    confirm_token=token,
                    params_preview={
                        "item_id": item.id,
                        "storage_location_id": loc.id,
                        "old_qty": old_qty,
                        "new_qty": new_qty,
                        "unit": item.unit,
                        "diff": [
                            {
                                "field": f"Stock @ {loc.name}",
                                "old": f"{old_qty:g} {item.unit}",
                                "new": f"{new_qty:g} {item.unit}",
                            }
                        ],
                    },
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared stock adjustment card for '{item.name}' at '{loc.name}'.",
            }

        # ---- 15. propose_send_message
        if tool_name == "propose_send_message":
            recipient_name = str(args.get("recipient_name") or "").strip()[:120]
            recipient_address = str(args.get("recipient_address") or "").strip()[:255]
            subject = str(args.get("subject") or "").strip()[:200]
            body = str(args.get("body") or "").strip()[:4000]
            channel = str(args.get("channel") or "email").strip().lower()
            if channel not in ("email", "webhook"):
                return {"ok": False, "error": "channel must be 'email' or 'webhook'."}
            if not subject or not body:
                return {"ok": False, "error": "subject and body are required."}
            if channel == "email" and (not recipient_address or "@" not in recipient_address):
                return {"ok": False, "error": "Valid recipient_address email is required for email channel."}

            params = {
                "recipient_name": recipient_name or recipient_address or "Recipient",
                "recipient_address": recipient_address,
                "subject": subject,
                "body": body,
                "channel": channel,
            }
            token = cls.sign_action_token(
                user_id=current_user.id,
                action_type="propose_send_message",
                params=params,
            )
            target_label = f"{params['recipient_name']} ({recipient_address})" if recipient_address else params["recipient_name"]
            actions_out.append(
                ProposedAssistantAction(
                    action_id=f"act-{uuid.uuid4().hex[:8]}",
                    action_type="propose_send_message",
                    title=f"Send {channel.upper()}: {subject}",
                    description=f"To {target_label} via {channel}.",
                    confirm_token=token,
                    params_preview={
                        "channel": channel,
                        "recipient_name": params["recipient_name"],
                        "recipient_address": recipient_address,
                        "subject": subject,
                        "body": body,
                    },
                )
            )
            return {
                "ok": True,
                "status": "awaiting_user_confirmation",
                "message": f"Prepared {channel} message card for '{target_label}'.",
            }

        # ---- Dynamic Remote MCP Tools (`mcp__<slug>__<tool_name>`)
        parsed_mcp = McpClientService.parse_namespaced_tool(tool_name)
        if parsed_mcp is not None:
            server_slug, raw_tool_name = parsed_mcp
            server = await McpClientService.get_server_by_slug(session, server_slug)
            if server is None or not server.enabled:
                return {"ok": False, "error": "mcp_server_unavailable"}
            if not McpClientService.user_has_server_permission(current_user, server):
                return {
                    "ok": False,
                    "error": "permission_denied",
                    "required_permission": server.min_permission or "item:read",
                }
            if server.require_confirmation:
                params = {
                    "server_slug": server.slug,
                    "server_name": server.name,
                    "tool_name": raw_tool_name,
                    "arguments": args,
                }
                token = cls.sign_action_token(
                    user_id=current_user.id,
                    action_type="mcp_call_tool",
                    params=params,
                )
                diff_rows = [
                    {
                        "field": str(k),
                        "old": "—",
                        "new": (
                            v
                            if isinstance(v, str)
                            else json.dumps(v, ensure_ascii=False, default=str)
                        )[:160],
                    }
                    for k, v in list(args.items())[:8]
                ]
                actions_out.append(
                    ProposedAssistantAction(
                        action_id=f"act-{uuid.uuid4().hex[:8]}",
                        action_type="mcp_call_tool",
                        title=f"MCP: {server.name} · {raw_tool_name}",
                        description=f"Execute remote MCP tool '{raw_tool_name}' on '{server.name}'.",
                        confirm_token=token,
                        params_preview={
                            "server_slug": server.slug,
                            "server_name": server.name,
                            "tool_name": raw_tool_name,
                            "arguments": args,
                            "diff": diff_rows,
                        },
                    )
                )
                return {
                    "ok": True,
                    "status": "awaiting_user_confirmation",
                    "message": f"Prepared confirmation card for MCP tool '{raw_tool_name}' on '{server.name}'.",
                }
            return await McpClientService.call_tool(
                session,
                server.slug,
                raw_tool_name,
                args,
                current_user,
            )

        return {"ok": False, "error": f"unknown_tool:{tool_name}"}

    # -------------------------------------------------------- Confirmed Action Execution

    @classmethod
    async def _find_action_message_by_token(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        confirm_token: str,
    ) -> tuple[AssistantMessage, int] | None:
        """Locate the persisted AssistantMessage row and proposed_actions index for a token."""
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        user_cond = (
            AssistantMessage.user_id.is_(None)
            if eff_uid is None
            else AssistantMessage.user_id == eff_uid
        )
        stmt = (
            select(AssistantMessage)
            .where(
                user_cond,
                AssistantMessage.role == "assistant",
                AssistantMessage.tool_calls_json.isnot(None),
            )
            .order_by(AssistantMessage.id.desc())
            .limit(100)
        )
        rows = (await session.execute(stmt)).scalars().all()
        for row in rows:
            meta = row.tool_calls_json
            if not isinstance(meta, dict):
                continue
            actions = meta.get("proposed_actions")
            if not isinstance(actions, list):
                continue
            for idx, act in enumerate(actions):
                if isinstance(act, dict) and act.get("confirm_token") == confirm_token:
                    return row, idx
        return None

    @classmethod
    async def _update_persisted_action_status(
        cls,
        session: AsyncSession,
        row: AssistantMessage,
        action_idx: int,
        *,
        status: str,
        executed_at: str | None = None,
        result_message: str | None = None,
        result_url: str | None = None,
    ) -> None:
        """Persist updated confirmation card status into AssistantMessage.tool_calls_json."""
        meta = copy.deepcopy(row.tool_calls_json) if isinstance(row.tool_calls_json, dict) else {}
        actions = list(meta.get("proposed_actions") or [])
        if action_idx < 0 or action_idx >= len(actions) or not isinstance(actions[action_idx], dict):
            return
        act = dict(actions[action_idx])
        act["status"] = status
        if executed_at is not None:
            act["executed_at"] = executed_at
        if result_message is not None:
            act["result_message"] = result_message
        if result_url is not None:
            act["result_url"] = result_url
        actions[action_idx] = act
        meta["proposed_actions"] = actions
        row.tool_calls_json = meta
        flag_modified(row, "tool_calls_json")
        await session.commit()

    @classmethod
    async def cancel_action(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        confirm_token: str,
    ) -> dict[str, Any]:
        """Mark a pending proposed action as cancelled in persisted chat history."""
        cls.verify_action_token(confirm_token, expected_user_id=current_user.id)
        found = await cls._find_action_message_by_token(session, current_user, confirm_token)
        if found is None:
            return {"ok": True, "status": "cancelled"}
        row, idx = found
        act = (row.tool_calls_json or {}).get("proposed_actions", [])[idx]
        if isinstance(act, dict) and act.get("status") == "executed":
            raise AssistantActionConflictError("Action has already been executed")
        await cls._update_persisted_action_status(session, row, idx, status="cancelled")
        return {"ok": True, "status": "cancelled"}

    @classmethod
    async def confirm_and_execute_action(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        confirm_token: str,
        *,
        locale: str = "en",
    ) -> dict[str, Any]:
        """Verify HMAC token & RBAC permissions, then execute a user-confirmed assistant action."""
        action_type, params = cls.verify_action_token(
            confirm_token, expected_user_id=current_user.id
        )
        found = await cls._find_action_message_by_token(session, current_user, confirm_token)
        if found is not None:
            row, idx = found
            existing_act = (row.tool_calls_json or {}).get("proposed_actions", [])[idx]
            existing_status = (
                existing_act.get("status") if isinstance(existing_act, dict) else None
            )
            if existing_status == "executed":
                raise AssistantActionConflictError("Action has already been executed")
            if existing_status == "cancelled":
                raise AssistantActionError("Action was cancelled")

        try:
            result = await cls._execute_confirmed_action(
                session, current_user, action_type, params
            )
        except (AssistantActionError, AssistantPermissionError) as exc:
            if found is not None:
                row, idx = found
                await cls._update_persisted_action_status(
                    session, row, idx, status="failed", result_message=str(exc)
                )
            raise

        executed_at = datetime.now(timezone.utc).isoformat()
        if found is not None:
            row, idx = found
            await cls._update_persisted_action_status(
                session,
                row,
                idx,
                status="executed",
                executed_at=executed_at,
                result_message=str(result.get("message") or ""),
                result_url=str(result.get("url") or "") or None,
            )
        result["status"] = "executed"
        result["executed_at"] = executed_at

        if action_type == "mcp_call_tool":
            await cls._persist_executed_mcp_tool_message(
                session,
                current_user,
                confirm_token=confirm_token,
                params=params,
                result=result,
            )
            followup_msg = await cls._run_followup_after_confirm(
                session,
                current_user,
                locale=locale,
            )
            if followup_msg is not None:
                result["followup_message"] = followup_msg
                result["followup_reply"] = followup_msg.get("content") or ""

        return result

    @classmethod
    async def _execute_confirmed_action(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        action_type: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute a validated assistant action against domain services."""

        if action_type == "trigger_pick_by_light":
            if not current_user.has_permission("hardware:trigger"):
                raise AssistantPermissionError("Missing required permission: hardware:trigger")
            loc_id = int(params["location_id"])
            loc = await InventoryService.get_location(session, loc_id)
            if loc is None:
                raise AssistantActionError("Storage location not found")
            res = await LocationHardwareService.illuminate_location(session, loc_id)
            return {
                "ok": True,
                "action_type": action_type,
                "hardware_ok": res.ok,
                "message": f"Pick-by-Light triggered for {loc.name} ({res.message}).",
                "url": f"/locations/{loc_id}",
            }

        if action_type == "add_to_restock_list":
            if not current_user.has_permission("restock:manage"):
                raise AssistantPermissionError("Missing required permission: restock:manage")
            item_id = int(params["item_id"])
            qty = float(params.get("qty") or 1.0)
            note = str(params.get("note") or "").strip()
            item = await session.get(Item, item_id)
            if item is None:
                raise AssistantActionError("Item not found")
            if not current_user.can_access_plugin(item.plugin_type):
                raise AssistantPermissionError(f"Plugin access denied: {item.plugin_type}")
            full_note = f"Assistant restock: {qty:g} {item.unit}" + (f" ({note})" if note else "")
            updated = await RestockService.update_status(
                session,
                item_id=item_id,
                restock_status=RestockStatus.NEEDED,
                restock_note=full_note[:500],
            )
            return {
                "ok": True,
                "action_type": action_type,
                "item_id": updated.id,
                "message": f"Added '{updated.name}' ({qty:g} {updated.unit}) to Restock List.",
                "url": "/restock",
            }

        if action_type == "create_project_draft":
            if not current_user.has_permission("project:use"):
                raise AssistantPermissionError("Missing required permission: project:use")
            owner_id = int(current_user.id or 1)
            project = await ProjectService.create_project(
                session,
                name=str(params["name"]),
                description=str(params.get("description") or "") or None,
                owner_user_id=owner_id,
            )
            assert project.id is not None
            added = 0
            for entry in params.get("items") or []:
                if not isinstance(entry, dict):
                    continue
                iid = int(entry["item_id"])
                it = await session.get(Item, iid)
                if it is None or not current_user.can_access_plugin(it.plugin_type):
                    continue
                await ProjectService.add_bom_item(
                    session,
                    project.id,
                    item_id=iid,
                    required_quantity=float(entry.get("qty") or 1.0),
                    notes=str(entry.get("notes") or "") or None,
                )
                added += 1
            return {
                "ok": True,
                "action_type": action_type,
                "project_id": project.id,
                "bom_items_added": added,
                "message": f"Created project draft '{project.name}' with {added} BOM item(s).",
                "url": f"/projects/{project.id}",
            }

        if action_type == "propose_wiki_page":
            if not current_user.has_permission("wiki:write"):
                raise AssistantPermissionError("Missing required permission: wiki:write")
            page = await WikiIndexService.save_page(
                session,
                slug=str(params["slug"]),
                title=str(params["title"]),
                body=str(params["markdown_content"]),
                linked_item_ids=list(params.get("linked_item_ids") or []),
                owner_user_id=current_user.id if (current_user.id and current_user.id > 0) else None,
            )
            return {
                "ok": True,
                "action_type": action_type,
                "slug": page.slug,
                "message": f"Saved LMWiki page '{page.title}' ([[{page.slug}]]).",
                "url": f"/wiki/{page.slug}",
            }

        if action_type == "propose_create_item":
            if not current_user.has_permission("item:create"):
                raise AssistantPermissionError("Missing required permission: item:create")
            plugin_type = str(params.get("plugin_type") or "electronics")
            if not current_user.can_access_plugin(plugin_type):
                raise AssistantPermissionError(f"Plugin access denied: {plugin_type}")
            created = await InventoryService.create_item(
                session,
                name=str(params["name"]),
                user_id=int(current_user.id or 1),
                plugin_type=plugin_type,
                description=params.get("description"),
                category_path=params.get("category_path"),
                unit=str(params.get("unit") or "pcs"),
                min_quantity=float(params.get("min_quantity") or 0.0),
                initial_quantity=float(params.get("initial_quantity") or 0.0),
                storage_location_id=params.get("storage_location_id"),
                attributes=params.get("attributes"),
            )
            return {
                "ok": True,
                "action_type": action_type,
                "item_id": created.id,
                "message": f"Created item '{created.name}' (#{created.id}).",
                "url": f"/items/{created.id}",
            }

        if action_type == "propose_update_item":
            if not current_user.has_permission("item:update"):
                raise AssistantPermissionError("Missing required permission: item:update")
            item_id = int(params["item_id"])
            item = await session.get(Item, item_id)
            if item is None:
                raise AssistantActionError("Item not found")
            if not current_user.can_access_plugin(item.plugin_type):
                raise AssistantPermissionError(f"Plugin access denied: {item.plugin_type}")
            updated = await InventoryService.update_item(
                session,
                item_id,
                name=str(params["name"]),
                description=params.get("description"),
                category_path=params.get("category_path"),
                unit=str(params.get("unit") or item.unit),
                min_quantity=float(params.get("min_quantity") if params.get("min_quantity") is not None else item.min_quantity),
                attributes=params.get("attributes"),
            )
            return {
                "ok": True,
                "action_type": action_type,
                "item_id": updated.id,
                "message": f"Updated item '{updated.name}' (#{updated.id}).",
                "url": f"/items/{updated.id}",
            }

        if action_type == "propose_adjust_stock":
            if not current_user.has_permission("stock:adjust"):
                raise AssistantPermissionError("Missing required permission: stock:adjust")
            item_id = int(params["item_id"])
            loc_id = int(params["storage_location_id"])
            item = await session.get(Item, item_id)
            if item is None:
                raise AssistantActionError("Item not found")
            if not current_user.can_access_plugin(item.plugin_type):
                raise AssistantPermissionError(f"Plugin access denied: {item.plugin_type}")
            reason_str = str(params.get("reason") or TransactionReason.USAGE.value)
            try:
                reason_enum = TransactionReason(reason_str)
            except ValueError:
                reason_enum = TransactionReason.USAGE
            stock = await InventoryService.adjust_stock(
                session,
                item_id=item_id,
                storage_location_id=loc_id,
                user_id=int(current_user.id or 1),
                delta=float(params.get("delta") or 0.0),
                set_quantity=params.get("set_quantity"),
                reason=reason_enum,
                note=params.get("note"),
            )
            return {
                "ok": True,
                "action_type": action_type,
                "item_id": item.id,
                "quantity": stock.quantity,
                "message": f"Adjusted stock for '{item.name}' to {stock.quantity:g} {item.unit}.",
                "url": f"/items/{item.id}",
            }

        if action_type == "propose_send_message":
            from app.services.notifications import NotificationService

            channel = str(params.get("channel") or "email").strip().lower()
            recipient_name = str(params.get("recipient_name") or "").strip()
            recipient_address = str(params.get("recipient_address") or "").strip()
            subject = str(params.get("subject") or "").strip()
            body = str(params.get("body") or "").strip()
            if channel == "webhook":
                ok, detail = await NotificationService.send_webhook(
                    subject,
                    body,
                    payload={
                        "recipient_name": recipient_name,
                        "recipient_address": recipient_address,
                        "source": "ask_beaker",
                    },
                    session=session,
                )
            elif channel == "email":
                ok, detail = await NotificationService.send_email(
                    recipient_address,
                    subject,
                    body,
                    session=session,
                )
            else:
                raise AssistantActionError(f"Unsupported message channel: {channel}")
            if not ok:
                raise AssistantActionError(f"Failed to send {channel}: {detail}")
            return {
                "ok": True,
                "action_type": action_type,
                "channel": channel,
                "message": f"Sent {channel} message '{subject}' ({detail}).",
            }

        if action_type == "mcp_call_tool":
            server_slug = str(params.get("server_slug") or "").strip()
            raw_tool_name = str(params.get("tool_name") or "").strip()
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            res = await McpClientService.call_tool(
                session,
                server_slug,
                raw_tool_name,
                arguments,
                current_user,
            )
            if res.get("error") == "permission_denied":
                req_perm = str(res.get("required_permission") or "item:read")
                raise AssistantPermissionError(f"Missing required permission: {req_perm}")
            if not res.get("ok"):
                raise AssistantActionError(str(res.get("error") or "MCP tool execution failed"))
            return {
                "ok": True,
                "action_type": action_type,
                "server_slug": server_slug,
                "tool_name": raw_tool_name,
                "result": res.get("result"),
                "message": str(
                    res.get("summary")
                    or f"Executed MCP tool '{raw_tool_name}' on '{server_slug}'."
                ),
            }

        raise AssistantActionError(f"Unsupported action type: {action_type}")

    # -------------------------------------------------------- Dual-Mode Chat Orchestrator

    @staticmethod
    def _build_system_prompt(*, locale: str, context: dict[str, Any] | None, web_search_on: bool) -> str:
        lang_hint = "German (Deutsch)" if str(locale).lower().startswith("de") else "English"
        ctx_line = ""
        if context:
            clean_ctx = {k: v for k, v in context.items() if v not in (None, "", [])}
            if clean_ctx:
                ctx_line = f"\nActive UI Context: {json.dumps(clean_ctx, ensure_ascii=False)}"
        web_line = (
            "Web search via SearXNG (`web_search`) is ENABLED as an external fallback."
            if web_search_on
            else "Offline-first mode: `web_search` is DISABLED; rely strictly on Beaker inventory, BOMs, datasheets, books, LMWiki, and user guides."
        )
        return (
            "You are Beaker, the concise, practical Makerspace & Electronics Workshop Assistant for BEAKER.\n"
            f"- Respond in {lang_hint} unless the user asks in another language.\n"
            "- STRICT ANTI-HALLUCINATION RULES:\n"
            "  * Never invent or guess URLs, item IDs, storage locations, or stock quantities from memory.\n"
            "  * Every external URL you output must appear verbatim in a tool result from this turn (`web_search`, `fetch_allowed_page`, `search_inventory`, `search_knowledge`, `search_wiki`, etc.).\n"
            "  * If a tool returns no results (`No matches found`), fails, or does not contain the requested information, answer honestly and clearly (e.g., \"Ich habe dazu keine Informationen gefunden.\" / \"I could not find any information on that.\") without fabricating gaps.\n"
            "  * Always cite the source for facts (Item ID, Wiki slug, or retrieved URL).\n"
            "- Always query tools (`search_inventory`, `get_location_contents`, `check_project_bom`, "
            "`search_knowledge`, `get_beaker_help`, `find_matching_parts_for_spec`) instead of guessing stock levels, bin locations, or datasheet ratings.\n"
            "- Controlled action tools (`trigger_pick_by_light`, `add_to_restock_list`, `create_project_draft`, `propose_wiki_page`, "
            "`propose_create_item`, `propose_update_item`, `propose_adjust_stock`, `propose_send_message`) "
            "create confirmation buttons in the UI—never claim an action was already executed before the user confirms it.\n"
            "- If a tool result (`role: tool` or `[Already executed tool result ...]`) is already present in the conversation history, "
            "use that result directly to answer the user and do NOT call or propose the same tool again unless the user explicitly asks to re-run it.\n"
            f"- {web_line}"
            f"{ctx_line}"
        )

    @classmethod
    async def _resolve_message_user_id(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
    ) -> int | None:
        raw_id = current_user.user.id
        if raw_id is None or int(raw_id) <= 0:
            return None
        uid = int(raw_id)
        existing = await session.get(User, uid)
        return uid if existing is not None else None

    @staticmethod
    def _serialize_thread(row: AssistantThread) -> dict[str, Any]:
        return {
            "id": row.id,
            "user_id": row.user_id,
            "title": row.title,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    _background_title_tasks: set[asyncio.Task[Any]] = set()

    @staticmethod
    def _default_thread_title(locale: str = "en") -> str:
        return "Neuer Chat" if str(locale).lower().startswith("de") else "New Chat"

    @staticmethod
    def _generate_thread_title(message: str, fallback: str = "Neuer Chat") -> str:
        clean = " ".join(str(message or "").strip().split())
        if not clean:
            return fallback

        lead_in_re = re.compile(
            r"^(?:"
            r"(?:hey|hi|hallo)\s+beaker[,:\s]+|"
            r"ich\s+(?:möchte|moechte|würde|wuerde|will)\s+(?:gerne\s+|gern\s+|mal\s+|bitte\s+)*|"
            r"(?:kannst|könntest|koenntest)\s+du\s+(?:mir\s+|mal\s+|bitte\s+)*|"
            r"(?:zeig|zeige|such|suche|find|finde|erklär|erklaer|erkläre|erklaere)\s+(?:mir\s+|mal\s+|bitte\s+)*|"
            r"hilf\s+mir\s+(?:bitte\s+|mal\s+)*(?:bei|mit)?\s*|"
            r"(?:wie\s+(?:kann\s+ich|funktioniert|macht\s+man)|was\s+ist|wo\s+finde\s+ich)\s+|"
            r"i\s+(?:would\s+like\s+to|want\s+to)\s+|"
            r"(?:can|could)\s+you\s+(?:please\s+|help\s+me\s+(?:with\s+)?)?|"
            r"(?:show|tell|find)\s+me\s+|"
            r"(?:how\s+(?:do\s+i|to)|what\s+is|where\s+(?:is|can\s+i\s+find))\s+|"
            r"(?:bitte|please)\s+"
            r")+",
            flags=re.IGNORECASE,
        )
        stripped = lead_in_re.sub("", clean).strip()
        if stripped and stripped != clean:
            stripped = re.sub(
                r"^(?:der|die|das|den|dem|des|ein|eine|einen|einem|einer|the|a|an)\s+",
                "",
                stripped,
                flags=re.IGNORECASE,
            ).strip()

        candidate = stripped if len(stripped.split()) >= 2 else clean
        words = candidate.split(" ")
        title = " ".join(words[:6]).rstrip(".,;:!?")
        if not title:
            title = " ".join(clean.split(" ")[:6]).rstrip(".,;:!?") or fallback
        elif len(words) > 6:
            title = f"{title}…"
        if title and title[0].islower():
            title = title[0].upper() + title[1:]
        return title[:80]

    @classmethod
    def _clean_llm_thread_title(cls, raw_title: str) -> str:
        text, _ = cls._extract_thinking_blocks(str(raw_title or ""))
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        first_line = re.sub(r"^#+\s*", "", first_line)
        first_line = " ".join(first_line.split()).strip(" \"'`«»„“”.,;:!?")
        return first_line[:60]

    @classmethod
    async def _refine_thread_title_with_llm(
        cls,
        thread_id: int,
        expected_current_title: str,
        user_message: str,
        assistant_reply: str,
        locale: str = "en",
    ) -> None:
        """Refine a newly created thread's title in the background via a tiny no-tool LLM call."""
        from app.database import get_session_factory

        async def _noop_tool(_name: str, _args: dict[str, Any]) -> dict[str, Any]:
            return {"ok": False}

        is_de = str(locale).lower().startswith("de")
        sys_prompt = (
            "Erstelle einen prägnanten Chat-Titel in 2 bis 5 Wörtern (in der Sprache der Frage). "
            "Gib NUR den Titel aus, ohne Anführungszeichen, Emojis oder Satzpunkt."
            if is_de
            else "Generate a concise 2 to 5 word chat title matching the user's language. "
            "Output ONLY the title, with no quotes, emojis, or trailing punctuation."
        )
        user_snippet = " ".join(str(user_message or "").split())[:280]
        reply_snippet = " ".join(str(assistant_reply or "").split())[:280]
        turns = [{"role": "user", "content": f"User: {user_snippet}\nAssistant: {reply_snippet}"}]

        try:
            session_factory = get_session_factory()
            async with session_factory() as session:
                llm_cfg = await SettingsService.get_effective_llm_config(session)
                if cls._llm_driver_override is not None:
                    raw_title, _, _ = await cls._llm_driver_override(
                        [{"role": "system", "content": sys_prompt}, *turns],
                        [],
                        _noop_tool,
                        llm_cfg,
                    )
                elif llm_cfg.provider == "gemini":
                    raw_title, _, _, _ = await cls._run_gemini_tool_loop(
                        sys_prompt, turns, [], _noop_tool, llm_cfg
                    )
                elif llm_cfg.provider == "anthropic":
                    raw_title, _, _, _ = await cls._run_anthropic_tool_loop(
                        sys_prompt, turns, [], _noop_tool, llm_cfg
                    )
                else:
                    raw_title, _, _, _ = await cls._run_openai_tool_loop(
                        [{"role": "system", "content": sys_prompt}, *turns],
                        [],
                        _noop_tool,
                        llm_cfg,
                    )
                refined = cls._clean_llm_thread_title(raw_title)
                if not refined or len(refined) < 2:
                    return
                row = await session.get(AssistantThread, thread_id)
                if row is not None and row.title == expected_current_title:
                    row.title = refined
                    session.add(row)
                    await session.commit()
        except Exception as exc:
            logger.debug("Background thread title refinement skipped: %s", exc)

    @classmethod
    async def list_threads(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
    ) -> list[dict[str, Any]]:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        cond = (
            AssistantThread.user_id.is_(None)
            if eff_uid is None
            else AssistantThread.user_id == eff_uid
        )
        stmt = (
            select(AssistantThread)
            .where(cond)
            .order_by(AssistantThread.updated_at.desc(), AssistantThread.id.desc())
        )
        rows = list((await session.execute(stmt)).scalars().all())
        return [cls._serialize_thread(r) for r in rows]

    @classmethod
    async def _enforce_thread_cap(
        cls,
        session: AsyncSession,
        eff_uid: int | None,
        max_threads: int,
    ) -> None:
        cond = (
            AssistantThread.user_id.is_(None)
            if eff_uid is None
            else AssistantThread.user_id == eff_uid
        )
        stmt = (
            select(AssistantThread)
            .where(cond)
            .order_by(AssistantThread.updated_at.asc(), AssistantThread.id.asc())
        )
        rows = list((await session.execute(stmt)).scalars().all())
        excess = len(rows) - max(1, int(max_threads))
        if excess > 0:
            to_delete_ids = [r.id for r in rows[:excess] if r.id is not None]
            if to_delete_ids:
                await session.execute(
                    delete(AssistantMessage).where(AssistantMessage.thread_id.in_(to_delete_ids))
                )
                await session.execute(
                    delete(AssistantThread).where(AssistantThread.id.in_(to_delete_ids))
                )

    @classmethod
    async def create_thread(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        title: str | None = None,
        locale: str = "en",
    ) -> dict[str, Any]:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        cfg = await SettingsService.get_effective_assistant_config(session)
        now_dt = utcnow()
        clean_title = " ".join(str(title or "").strip().split())[:120] or cls._default_thread_title(locale)
        row = AssistantThread(
            user_id=eff_uid,
            title=clean_title,
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(row)
        await session.flush()
        await cls._enforce_thread_cap(session, eff_uid, cfg.max_threads_per_user)
        await session.commit()
        await session.refresh(row)
        return cls._serialize_thread(row)

    @classmethod
    async def _get_owned_thread(
        cls,
        session: AsyncSession,
        eff_uid: int | None,
        thread_id: int,
    ) -> AssistantThread | None:
        cond = (
            AssistantThread.user_id.is_(None)
            if eff_uid is None
            else AssistantThread.user_id == eff_uid
        )
        stmt = select(AssistantThread).where(AssistantThread.id == thread_id, cond)
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def delete_thread(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        thread_id: int,
    ) -> bool:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        thread = await cls._get_owned_thread(session, eff_uid, thread_id)
        if thread is None:
            return False
        await session.execute(
            delete(AssistantMessage).where(AssistantMessage.thread_id == thread_id)
        )
        await session.execute(
            delete(AssistantThread).where(AssistantThread.id == thread_id)
        )
        await session.commit()
        return True

    @staticmethod
    def _serialize_message(row: AssistantMessage) -> dict[str, Any]:
        raw_meta = row.tool_calls_json
        tool_calls: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        proposed_actions: list[dict[str, Any]] = []
        status = "ok"
        debug_info: dict[str, Any] | None = None
        thinking: str | None = None
        if isinstance(raw_meta, dict):
            tool_calls = list(raw_meta.get("tool_calls") or [])
            citations = list(raw_meta.get("citations") or [])
            if raw_meta.get("status"):
                status = str(raw_meta["status"])
            if isinstance(raw_meta.get("debug_info"), dict):
                debug_info = dict(raw_meta["debug_info"])
            if raw_meta.get("thinking"):
                thinking = str(raw_meta["thinking"])
            for raw_act in list(raw_meta.get("proposed_actions") or []):
                if isinstance(raw_act, dict):
                    act_copy = dict(raw_act)
                    if not act_copy.get("status"):
                        act_copy["status"] = "pending"
                    proposed_actions.append(act_copy)
        elif isinstance(raw_meta, list):
            tool_calls = list(raw_meta)
        return {
            "id": row.id,
            "thread_id": row.thread_id,
            "user_id": row.user_id,
            "role": row.role,
            "content": row.content,
            "status": status,
            "debug_info": debug_info,
            "thinking": thinking,
            "tool_calls": tool_calls,
            "citations": citations,
            "proposed_actions": proposed_actions,
            "tool_calls_json": raw_meta,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @classmethod
    async def list_history(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        thread_id: int | None = None,
        limit: int = 200,
        include_tool_messages: bool = False,
    ) -> list[dict[str, Any]]:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        cond = (
            AssistantMessage.user_id.is_(None)
            if eff_uid is None
            else AssistantMessage.user_id == eff_uid
        )
        filters = [cond]
        if thread_id is not None:
            owned = await cls._get_owned_thread(session, eff_uid, int(thread_id))
            if owned is None:
                return []
            filters.append(AssistantMessage.thread_id == int(thread_id))
        else:
            # Default to the user's most recently updated thread if any exist
            t_cond = (
                AssistantThread.user_id.is_(None)
                if eff_uid is None
                else AssistantThread.user_id == eff_uid
            )
            latest_thread = (
                await session.execute(
                    select(AssistantThread)
                    .where(t_cond)
                    .order_by(AssistantThread.updated_at.desc(), AssistantThread.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if latest_thread is not None:
                filters.append(AssistantMessage.thread_id == latest_thread.id)
        if not include_tool_messages:
            filters.append(AssistantMessage.role != "tool")
        if limit > 0:
            stmt = (
                select(AssistantMessage)
                .where(*filters)
                .order_by(AssistantMessage.created_at.desc(), AssistantMessage.id.desc())
                .limit(limit)
            )
            rows = list(reversed(list((await session.execute(stmt)).scalars().all())))
        else:
            stmt = (
                select(AssistantMessage)
                .where(*filters)
                .order_by(AssistantMessage.created_at.asc(), AssistantMessage.id.asc())
            )
            rows = list((await session.execute(stmt)).scalars().all())
        return [cls._serialize_message(r) for r in rows]

    @classmethod
    async def _persist_executed_mcp_tool_message(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        confirm_token: str,
        params: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        """Persist an executed MCP tool result as a `role='tool'` history message."""
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        server_slug = str(params.get("server_slug") or result.get("server_slug") or "").strip()
        raw_tool_name = str(params.get("tool_name") or result.get("tool_name") or "").strip()
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        namespaced = (
            f"mcp__{server_slug}__{raw_tool_name}"
            if server_slug and raw_tool_name
            else (raw_tool_name or "mcp_tool")
        )
        tool_payload = {
            "ok": bool(result.get("ok", True)),
            "tool": namespaced,
            "server_slug": server_slug,
            "tool_name": raw_tool_name,
            "arguments": arguments,
            "result": result.get("result"),
            "message": result.get("message") or "",
        }
        row = AssistantMessage(
            user_id=eff_uid,
            role="tool",
            content=json.dumps(tool_payload, ensure_ascii=False, default=str),
            tool_calls_json={
                "tool_call_id": f"call_{uuid.uuid4().hex[:12]}",
                "name": namespaced,
                "server_slug": server_slug,
                "tool_name": raw_tool_name,
                "arguments": arguments,
                "confirm_token": confirm_token,
            },
        )
        session.add(row)
        await session.commit()

    @staticmethod
    def _build_llm_history_messages(
        history_turns: list[dict[str, Any]],
        *,
        provider: str,
    ) -> list[dict[str, Any]]:
        """Convert persisted history turns (including `role='tool'`) to LLM message format."""
        out: list[dict[str, Any]] = []
        is_text_only_tool_provider = provider in ("gemini", "anthropic")
        for turn in history_turns[-20:]:
            if not isinstance(turn, dict):
                continue
            r = str(turn.get("role") or "").strip().lower()
            c = str(turn.get("content") or "").strip()
            if r in ("user", "assistant") and c:
                out.append({"role": r, "content": c[:4000]})
            elif r == "tool" and c:
                meta = turn.get("tool_calls_json")
                meta_dict = meta if isinstance(meta, dict) else {}
                t_name = str(meta_dict.get("name") or "mcp_tool")
                t_call_id = str(meta_dict.get("tool_call_id") or f"call_{uuid.uuid4().hex[:8]}")
                t_args = meta_dict.get("arguments")
                args_dict = t_args if isinstance(t_args, dict) else {}
                t_content = c[:8000]
                if is_text_only_tool_provider:
                    out.append(
                        {
                            "role": "user",
                            "content": f"[Already executed tool result for {t_name}]:\n{t_content}",
                        }
                    )
                else:
                    tc_entry = {
                        "id": t_call_id,
                        "type": "function",
                        "function": {
                            "name": t_name,
                            "arguments": json.dumps(args_dict, ensure_ascii=False, default=str),
                        },
                    }
                    if out and out[-1].get("role") == "assistant":
                        existing_tcs = out[-1].get("tool_calls")
                        if isinstance(existing_tcs, list):
                            existing_tcs.append(tc_entry)
                        else:
                            out[-1]["tool_calls"] = [tc_entry]
                    else:
                        out.append(
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [tc_entry],
                            }
                        )
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": t_call_id,
                            "name": t_name,
                            "content": t_content,
                        }
                    )
        return out

    @classmethod
    async def _run_followup_after_confirm(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        locale: str = "en",
    ) -> dict[str, Any] | None:
        """Run an automatic follow-up LLM turn after a confirmed MCP tool execution."""
        llm_cfg = await SettingsService.get_effective_llm_config(session)
        assistant_cfg = await SettingsService.get_effective_assistant_config(session)
        tools = cls.build_tool_declarations(include_web_search=assistant_cfg.can_web_search)
        mcp_tools = await McpClientService.list_active_tools(session, current_user)
        if mcp_tools:
            tools.extend(mcp_tools)
        sys_prompt = cls._build_system_prompt(
            locale=locale,
            context=None,
            web_search_on=assistant_cfg.can_web_search,
        )
        history_turns = await cls.list_history(
            session, current_user, limit=20, include_tool_messages=True
        )
        hist_provider = (
            "openai_compatible" if cls._llm_driver_override is not None else llm_cfg.provider
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            *cls._build_llm_history_messages(history_turns, provider=hist_provider),
        ]

        tool_trace: list[dict[str, Any]] = []
        proposed_actions: list[ProposedAssistantAction] = []
        citations: list[AssistantCitation] = []

        async def _tool_runner(t_name: str, t_args: dict[str, Any]) -> dict[str, Any]:
            return await cls._execute_turn_tool(
                session=session,
                current_user=current_user,
                tool_name=t_name,
                tool_args=t_args,
                locale=locale,
                proposed_actions_sink=proposed_actions,
                citations_sink=citations,
                tool_trace=tool_trace,
                web_search_state=web_search_state,
            )

        web_search_state: dict[str, Any] = {"count": 0, "cache": {}}

        t0 = time.perf_counter()
        p_toks = 0
        c_toks = 0
        loop_meta: dict[str, Any] = {}
        try:
            if cls._llm_driver_override is not None:
                reply_text, p_toks, c_toks = await cls._llm_driver_override(
                    messages, tools, _tool_runner, llm_cfg
                )
                if not str(reply_text or "").strip() and tool_trace:
                    loop_meta["synthesis_attempted"] = True
                    synth_msgs = [
                        *messages,
                        {"role": "user", "content": SYNTHESIS_NUDGE_PROMPT},
                    ]
                    s_text, sp, sc = await cls._llm_driver_override(
                        synth_msgs, [], _tool_runner, llm_cfg
                    )
                    reply_text = s_text
                    p_toks += sp
                    c_toks += sc
            elif llm_cfg.provider == "gemini":
                reply_text, p_toks, c_toks, loop_meta = await cls._run_gemini_tool_loop(
                    sys_prompt, messages[1:], tools, _tool_runner, llm_cfg
                )
            elif llm_cfg.provider == "anthropic":
                reply_text, p_toks, c_toks, loop_meta = await cls._run_anthropic_tool_loop(
                    sys_prompt, messages[1:], tools, _tool_runner, llm_cfg
                )
            else:
                reply_text, p_toks, c_toks, loop_meta = await cls._run_openai_tool_loop(
                    messages, tools, _tool_runner, llm_cfg
                )
        except Exception as exc:
            logger.warning(
                "Assistant follow-up LLM turn after confirm failed (provider=%s model=%s tool_calls=%d): %s",
                llm_cfg.provider,
                llm_cfg.model,
                len(tool_trace),
                exc,
            )
            return None

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        if p_toks <= 0:
            p_toks = max(1, sum(len(str(m.get("content") or "")) for m in messages) // 4)
        if c_toks <= 0:
            c_toks = max(1, len(reply_text) // 4)

        try:
            session.add(
                AiUsageLog(
                    job_id=f"assist-{uuid.uuid4().hex[:10]}",
                    provider=llm_cfg.provider,
                    model=llm_cfg.model,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    total_tokens=p_toks + c_toks,
                    duration_ms=elapsed_ms,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()

        eff_uid = await cls._resolve_message_user_id(session, current_user)
        meta_payload: dict[str, Any] | None = None
        if tool_trace or citations or proposed_actions:
            meta_payload = {
                "tool_calls": tool_trace,
                "citations": [c.to_dict() for c in citations[:10]],
                "proposed_actions": [a.to_dict() for a in proposed_actions],
            }
        assistant_row = AssistantMessage(
            user_id=eff_uid,
            role="assistant",
            content=reply_text.strip(),
            tool_calls_json=meta_payload,
        )
        session.add(assistant_row)
        await session.commit()
        await session.refresh(assistant_row)
        return cls._serialize_message(assistant_row)

    @classmethod
    async def clear_history(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        thread_id: int | None = None,
    ) -> int:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        cond = (
            AssistantMessage.user_id.is_(None)
            if eff_uid is None
            else AssistantMessage.user_id == eff_uid
        )
        filters = [cond]
        if thread_id is not None:
            owned = await cls._get_owned_thread(session, eff_uid, int(thread_id))
            if owned is None:
                return 0
            filters.append(AssistantMessage.thread_id == int(thread_id))
        res = await session.execute(delete(AssistantMessage).where(*filters))
        await session.commit()
        return int(res.rowcount or 0)

    @classmethod
    async def _resolve_or_create_thread(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        thread_id: int | None = None,
        locale: str = "en",
    ) -> AssistantThread:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        if thread_id is not None:
            owned = await cls._get_owned_thread(session, eff_uid, int(thread_id))
            if owned is None:
                raise AssistantActionError("Thread not found")
            return owned
        t_cond = (
            AssistantThread.user_id.is_(None)
            if eff_uid is None
            else AssistantThread.user_id == eff_uid
        )
        latest = (
            await session.execute(
                select(AssistantThread)
                .where(t_cond)
                .order_by(AssistantThread.updated_at.desc(), AssistantThread.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if latest is not None:
            return latest
        cfg = await SettingsService.get_effective_assistant_config(session)
        now_dt = utcnow()
        row = AssistantThread(
            user_id=eff_uid,
            title=cls._default_thread_title(locale),
            created_at=now_dt,
            updated_at=now_dt,
        )
        session.add(row)
        await session.flush()
        await cls._enforce_thread_cap(session, eff_uid, cfg.max_threads_per_user)
        return row

    @classmethod
    async def save_turn(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        user_message: str,
        outcome: AssistantReply,
        thread_id: int | None = None,
        locale: str = "en",
    ) -> int:
        eff_uid = await cls._resolve_message_user_id(session, current_user)
        thread = await cls._resolve_or_create_thread(
            session, current_user, thread_id=thread_id, locale=locale
        )
        was_default_title = thread.title in ("Neuer Chat", "New Chat", "Chat")
        if was_default_title:
            thread.title = cls._generate_thread_title(
                user_message, fallback=cls._default_thread_title(locale)
            )
        assigned_title = thread.title
        thread.updated_at = utcnow()
        session.add(thread)

        meta_payload: dict[str, Any] | None = None
        if (
            outcome.tool_calls
            or outcome.citations
            or outcome.proposed_actions
            or outcome.status != "ok"
            or outcome.debug_info
            or outcome.thinking
        ):
            meta_payload = {
                "tool_calls": outcome.tool_calls,
                "citations": [c.to_dict() for c in outcome.citations],
                "proposed_actions": [a.to_dict() for a in outcome.proposed_actions],
            }
            if outcome.status != "ok":
                meta_payload["status"] = outcome.status
            if outcome.debug_info:
                meta_payload["debug_info"] = outcome.debug_info
            if outcome.thinking:
                meta_payload["thinking"] = outcome.thinking
        user_row = AssistantMessage(
            thread_id=thread.id,
            user_id=eff_uid,
            role="user",
            content=user_message,
            tool_calls_json=None,
        )
        session.add(user_row)
        await session.flush()
        assistant_row = AssistantMessage(
            thread_id=thread.id,
            user_id=eff_uid,
            role="assistant",
            content=outcome.reply,
            tool_calls_json=meta_payload,
        )
        session.add(assistant_row)
        await session.commit()
        saved_thread_id = int(thread.id or 0)
        if (
            was_default_title
            and saved_thread_id > 0
            and outcome.status == "ok"
            and str(outcome.reply or "").strip()
            and cls._llm_driver_override is None
        ):
            try:
                task = asyncio.create_task(
                    cls._refine_thread_title_with_llm(
                        saved_thread_id,
                        assigned_title,
                        user_message,
                        outcome.reply,
                        locale=locale,
                    )
                )
                cls._background_title_tasks.add(task)
                task.add_done_callback(cls._background_title_tasks.discard)
            except RuntimeError:
                pass
        return saved_thread_id

    @classmethod
    async def process_uploaded_file(
        cls,
        *,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        """Validate and extract context from an uploaded image, PDF, or CSV/BOM file."""
        clean_name = (filename or "attachment").strip()[:160] or "attachment"
        ext = clean_name.rsplit(".", 1)[-1].lower() if "." in clean_name else ""
        ctype = (content_type or "").split(";")[0].strip().lower()

        max_bytes = 10 * 1024 * 1024
        if not data:
            raise AssistantActionError("Uploaded file is empty")
        if len(data) > max_bytes:
            raise AssistantActionError("Uploaded file exceeds 10 MB limit")

        is_image = ctype.startswith("image/") or ext in {"png", "jpg", "jpeg", "webp", "gif"}
        is_pdf = ctype == "application/pdf" or ext == "pdf"
        is_csv_bom = (
            ctype in {"text/csv", "text/tab-separated-values", "text/plain", "application/csv"}
            or ext in {"csv", "tsv", "txt", "bom"}
        )

        if not (is_image or is_pdf or is_csv_bom):
            raise AssistantActionError(
                f"Unsupported file type '{clean_name}'. Allowed: images, PDF, CSV/BOM."
            )

        att_id = f"att-{uuid.uuid4().hex[:10]}"
        if is_image:
            mime = ctype if ctype.startswith("image/") else f"image/{'jpeg' if ext in ('jpg', 'jpeg') else (ext or 'png')}"
            b64_preview = ""
            if len(data) <= 2 * 1024 * 1024:
                b64_preview = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            return {
                "id": att_id,
                "filename": clean_name,
                "content_type": mime,
                "kind": "image",
                "size": len(data),
                "extracted_text": "",
                "data_url": b64_preview,
            }

        if is_pdf:
            from app.services.document_extract_service import extract_pdf_document

            extracted = extract_pdf_document(data)
            text = (extracted.text or "").strip()[:12000]
            return {
                "id": att_id,
                "filename": clean_name,
                "content_type": "application/pdf",
                "kind": "pdf",
                "size": len(data),
                "page_count": extracted.page_count,
                "extracted_text": text,
            }

        # CSV / BOM / TSV / TXT
        try:
            decoded = data.decode("utf-8")
        except UnicodeDecodeError:
            decoded = data.decode("latin-1", errors="replace")
        return {
            "id": att_id,
            "filename": clean_name,
            "content_type": ctype or "text/csv",
            "kind": "csv",
            "size": len(data),
            "extracted_text": decoded.strip()[:12000],
        }

    @classmethod
    async def chat(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
        *,
        message: str,
        history: list[dict[str, str]] | None = None,
        context: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        locale: str = "en",
        persist_history: bool = True,
        thread_id: int | None = None,
        web_search: bool | None = None,
    ) -> AssistantReply:
        clean_atts = [a for a in (attachments or []) if isinstance(a, dict)][:5]
        clean_msg = (message or "").strip()
        if not clean_msg and clean_atts:
            names = ", ".join(str(a.get("filename") or "file") for a in clean_atts)
            clean_msg = f"Analyze attached file(s): {names}"
        if not clean_msg:
            raise ValueError("Message must not be empty")

        if thread_id is not None:
            eff_uid = await cls._resolve_message_user_id(session, current_user)
            owned = await cls._get_owned_thread(session, eff_uid, int(thread_id))
            if owned is None:
                raise AssistantActionError("Thread not found")

        llm_prompt_msg = clean_msg[:4000]
        if clean_atts:
            att_blocks: list[str] = []
            for att in clean_atts:
                fname = str(att.get("filename") or "attachment")[:120]
                kind = str(att.get("kind") or "file")
                ext_text = str(att.get("extracted_text") or "").strip()[:6000]
                if ext_text:
                    att_blocks.append(f"[Attachment: {fname} ({kind})]\n{ext_text}")
                else:
                    att_blocks.append(f"[Attachment: {fname} ({kind}, {att.get('size', 0)} bytes)]")
            llm_prompt_msg = f"{llm_prompt_msg}\n\n" + "\n\n".join(att_blocks)

        llm_cfg = await SettingsService.get_effective_llm_config(session)
        assistant_cfg = await SettingsService.get_effective_assistant_config(session)
        effective_web_search = bool(assistant_cfg.can_web_search) and (web_search is not False)
        tools = cls.build_tool_declarations(include_web_search=effective_web_search)
        mcp_tools = await McpClientService.list_active_tools(session, current_user)
        if mcp_tools:
            tools.extend(mcp_tools)
        sys_prompt = cls._build_system_prompt(
            locale=locale,
            context=context,
            web_search_on=effective_web_search,
        )

        effective_history = history
        if not effective_history and persist_history:
            try:
                effective_history = await cls.list_history(
                    session,
                    current_user,
                    thread_id=thread_id,
                    limit=20,
                    include_tool_messages=True,
                )
            except Exception:
                effective_history = []

        hist_provider = (
            "openai_compatible" if cls._llm_driver_override is not None else llm_cfg.provider
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            *cls._build_llm_history_messages(effective_history or [], provider=hist_provider),
        ]
        messages.append({"role": "user", "content": llm_prompt_msg[:16000]})

        tool_trace: list[dict[str, Any]] = []
        proposed_actions: list[ProposedAssistantAction] = []
        citations: list[AssistantCitation] = []
        allowed_urls: set[str] = set()

        web_search_state: dict[str, Any] = {"count": 0, "cache": {}}

        async def _tool_runner(t_name: str, t_args: dict[str, Any]) -> dict[str, Any]:
            return await cls._execute_turn_tool(
                session=session,
                current_user=current_user,
                tool_name=t_name,
                tool_args=t_args,
                locale=locale,
                proposed_actions_sink=proposed_actions,
                citations_sink=citations,
                tool_trace=tool_trace,
                web_search_state=web_search_state,
                allowed_urls_sink=allowed_urls,
            )

        t0 = time.perf_counter()
        p_toks = 0
        c_toks = 0
        loop_meta: dict[str, Any] = {}
        try:
            if cls._llm_driver_override is not None:
                reply_text, p_toks, c_toks = await cls._llm_driver_override(
                    messages, tools, _tool_runner, llm_cfg
                )
                if not str(reply_text or "").strip() and tool_trace:
                    loop_meta["synthesis_attempted"] = True
                    synth_msgs = [
                        *messages,
                        {"role": "user", "content": SYNTHESIS_NUDGE_PROMPT},
                    ]
                    s_text, sp, sc = await cls._llm_driver_override(
                        synth_msgs, [], _tool_runner, llm_cfg
                    )
                    reply_text = s_text
                    p_toks += sp
                    c_toks += sc
            elif llm_cfg.provider == "gemini":
                reply_text, p_toks, c_toks, loop_meta = await cls._run_gemini_tool_loop(
                    sys_prompt, messages[1:], tools, _tool_runner, llm_cfg
                )
            elif llm_cfg.provider == "anthropic":
                reply_text, p_toks, c_toks, loop_meta = await cls._run_anthropic_tool_loop(
                    sys_prompt, messages[1:], tools, _tool_runner, llm_cfg
                )
            else:
                reply_text, p_toks, c_toks, loop_meta = await cls._run_openai_tool_loop(
                    messages, tools, _tool_runner, llm_cfg
                )
        except Exception as exc:
            err_detail = str(exc) or exc.__class__.__name__
            logger.warning(
                "Assistant LLM provider error (provider=%s model=%s finish_reason=error tool_calls_count=%d error_message=%s)",
                llm_cfg.provider,
                llm_cfg.model,
                len(tool_trace),
                err_detail,
            )
            fallback_reply = await cls._offline_tool_fallback(
                clean_msg, _tool_runner, locale=locale
            )
            if fallback_reply is None:
                is_de = str(locale).lower().startswith("de")
                err_msg = (
                    "Der konfigurierte LLM-Endpunkt ist aktuell nicht erreichbar und die lokale Offline-Suche lieferte keine direkten Treffer."
                    if is_de
                    else "The configured LLM endpoint is currently unreachable and offline search returned no direct matches."
                )
                raise AssistantLlmUnreachableError(
                    err_msg,
                    code="llm_unreachable",
                    detail=err_detail,
                    status_code=503,
                    debug_info={
                        "provider": llm_cfg.provider,
                        "model": llm_cfg.model,
                        "finish_reason": "error",
                        "tool_calls_count": len(tool_trace),
                        "error_message": err_detail,
                    },
                ) from exc
            reply_text = fallback_reply

        raw_reply_text, thinking_text = cls._extract_thinking_blocks(str(reply_text or ""))
        reply_text = cls._sanitize_reply_urls(raw_reply_text, allowed_urls, locale=locale)

        reply_status = "ok"
        debug_info: dict[str, Any] | None = None
        if not str(reply_text or "").strip():
            reply_text, debug_info = cls._build_empty_reply_diagnostic(
                locale=locale,
                provider=llm_cfg.provider,
                model=llm_cfg.model,
                tool_calls_count=len(tool_trace),
                loop_meta=loop_meta,
            )
            reply_status = "error"

        elapsed_ms = max(1, int((time.perf_counter() - t0) * 1000))
        if p_toks <= 0:
            p_toks = max(1, sum(len(str(m.get("content") or "")) for m in messages) // 4)
        if c_toks <= 0:
            c_toks = max(1, len(reply_text) // 4)

        try:
            session.add(
                AiUsageLog(
                    job_id=f"assist-{uuid.uuid4().hex[:10]}",
                    provider=llm_cfg.provider,
                    model=llm_cfg.model,
                    prompt_tokens=p_toks,
                    completion_tokens=c_toks,
                    total_tokens=p_toks + c_toks,
                    duration_ms=elapsed_ms,
                )
            )
            await session.commit()
        except Exception:
            await session.rollback()

        outcome = AssistantReply(
            reply=reply_text.strip(),
            tool_calls=tool_trace,
            proposed_actions=proposed_actions,
            citations=citations[:10],
            provider=llm_cfg.provider,
            model=llm_cfg.model,
            status=reply_status,
            debug_info=debug_info,
            thread_id=thread_id,
            thinking=thinking_text,
        )
        if persist_history:
            try:
                saved_tid = await cls.save_turn(
                    session,
                    current_user,
                    user_message=clean_msg[:4000],
                    outcome=outcome,
                    thread_id=thread_id,
                    locale=locale,
                )
                outcome.thread_id = saved_tid
            except Exception as exc:
                logger.warning("Failed to persist assistant chat turn: %s", exc)
                await session.rollback()

        return outcome

    # -------------------------------------------------------- URL Guardrails, Thinking & Turn Tool Guard

    @staticmethod
    def _extract_thinking_blocks(text: str) -> tuple[str, str | None]:
        """Extract `<think>...</think>` blocks from model output and strip them from reply text."""
        if not text:
            return "", None
        blocks: list[str] = []

        def _collect(match: re.Match[str]) -> str:
            inner = (match.group(1) or "").strip()
            if inner:
                blocks.append(inner)
            return ""

        cleaned = re.sub(r"<think>(.*?)</think>", _collect, text, flags=re.IGNORECASE | re.DOTALL)
        thinking = "\n\n".join(blocks).strip() if blocks else None
        return cleaned.strip(), thinking

    @staticmethod
    def _extract_urls_from_obj(obj: Any, out: set[str]) -> None:
        """Recursively collect http(s) URLs from tool result structures."""
        if isinstance(obj, str):
            for match in re.findall(r"https?://[^\s<>\"'`\])]+", obj):
                cleaned = match.rstrip(".,;:!?")
                if cleaned:
                    out.add(cleaned)
                    out.add(cleaned.rstrip("/"))
        elif isinstance(obj, dict):
            for val in obj.values():
                AssistantService._extract_urls_from_obj(val, out)
        elif isinstance(obj, (list, tuple, set)):
            for item in obj:
                AssistantService._extract_urls_from_obj(item, out)

    @staticmethod
    def _is_url_allowed(url: str, allowed_urls: set[str]) -> bool:
        raw = str(url or "").strip()
        if not raw:
            return True
        if raw.startswith("/") and not raw.startswith("//"):
            return True
        if raw.startswith("#"):
            return True
        norm = raw.rstrip(".,;:!?")
        return norm in allowed_urls or norm.rstrip("/") in allowed_urls

    @classmethod
    def _sanitize_reply_urls(
        cls,
        text: str,
        allowed_urls: set[str],
        *,
        locale: str = "en",
    ) -> str:
        """Remove or neutralize external URLs not present in this turn's tool outputs."""
        if not text:
            return text
        unverified = (
            "(Link nicht verifiziert)"
            if str(locale).lower().startswith("de")
            else "(Link not verified)"
        )

        def _replace_md_link(match: re.Match[str]) -> str:
            label = match.group(1)
            url = (match.group(2) or "").strip()
            if not re.match(r"^https?://", url, flags=re.IGNORECASE):
                return match.group(0)
            if cls._is_url_allowed(url, allowed_urls):
                return match.group(0)
            return f"{label} {unverified}" if label else unverified

        out = re.sub(r"\[([^\]]*)\]\(([^)\s]+)\)", _replace_md_link, text)

        def _replace_bare_url(match: re.Match[str]) -> str:
            full = match.group(0)
            trimmed = full.rstrip(".,;:!?)")
            suffix = full[len(trimmed):]
            if cls._is_url_allowed(trimmed, allowed_urls):
                return full
            return f"{unverified}{suffix}"

        out = re.sub(r"https?://[^\s<>\"'`\])]+", _replace_bare_url, out, flags=re.IGNORECASE)
        return out

    @staticmethod
    def _annotate_empty_tool_result(res: dict[str, Any]) -> dict[str, Any]:
        """Ensure empty tool results explicitly state `No matches found` for the LLM."""
        if not isinstance(res, dict) or not res.get("ok", True):
            return res
        is_empty = False
        if "count" in res and int(res.get("count") or 0) == 0:
            is_empty = True
        else:
            for key in ("items", "hits", "matches", "results"):
                if key in res and isinstance(res[key], list) and len(res[key]) == 0:
                    is_empty = True
                    break
        if is_empty and not res.get("message"):
            return {**res, "message": "No matches found"}
        return res

    @staticmethod
    def _summarize_tool_step(
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        res: dict[str, Any],
        duration_ms: int,
        locale: str,
    ) -> dict[str, Any]:
        is_de = str(locale).lower().startswith("de")
        ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
        err = str(res.get("error") or "").strip() if isinstance(res, dict) and not ok else ""
        compact_args: dict[str, Any] = {}
        for k, v in (tool_args or {}).items():
            s = str(v)
            compact_args[str(k)] = s if len(s) <= 80 else f"{s[:77]}..."

        hit_count: int | None = None
        if isinstance(res, dict) and ok:
            if "count" in res and res.get("count") is not None:
                try:
                    hit_count = int(res["count"])
                except (TypeError, ValueError):
                    hit_count = None
            else:
                for key in ("items", "hits", "matches", "results"):
                    if key in res and isinstance(res[key], list):
                        hit_count = len(res[key])
                        break

        if not ok:
            status_label = (f"Fehler: {err}" if err else "Fehler") if is_de else (f"Error: {err}" if err else "Error")
        elif hit_count is not None:
            status_label = f"{hit_count} Treffer" if is_de else (f"{hit_count} match" if hit_count == 1 else f"{hit_count} matches")
        else:
            status_label = "OK"

        step: dict[str, Any] = {
            "tool": tool_name,
            "args": compact_args,
            "ok": ok,
            "duration_ms": duration_ms,
            "status_label": status_label,
        }
        if err:
            step["error"] = err
        return step

    @classmethod
    async def _execute_turn_tool(
        cls,
        *,
        session: AsyncSession,
        current_user: CurrentUserContext,
        tool_name: str,
        tool_args: dict[str, Any],
        locale: str,
        proposed_actions_sink: list[ProposedAssistantAction],
        citations_sink: list[AssistantCitation],
        tool_trace: list[dict[str, Any]],
        web_search_state: dict[str, Any],
        allowed_urls_sink: set[str] | None = None,
    ) -> dict[str, Any]:
        """Execute a tool call within a single turn, deduplicating and capping web_search."""
        t_start = time.perf_counter()
        if tool_name == "web_search":
            norm_q = " ".join(str(tool_args.get("query") or "").lower().split())
            cache: dict[str, dict[str, Any]] = web_search_state.setdefault("cache", {})
            if norm_q and norm_q in cache:
                cached = {**cache[norm_q], "deduplicated": True}
                if allowed_urls_sink is not None:
                    cls._extract_urls_from_obj(cached, allowed_urls_sink)
                return cached
            count = int(web_search_state.get("count") or 0)
            if count >= MAX_WEB_SEARCHES_PER_TURN:
                dur_ms = max(1, int((time.perf_counter() - t_start) * 1000))
                limit_res = {
                    "ok": False,
                    "error": "web_search_limit_reached",
                    "message": (
                        f"Maximum web_search calls per turn ({MAX_WEB_SEARCHES_PER_TURN}) reached. "
                        "Synthesize an answer from the results already gathered."
                    ),
                }
                tool_trace.append(
                    cls._summarize_tool_step(
                        tool_name=tool_name,
                        tool_args=tool_args,
                        res=limit_res,
                        duration_ms=dur_ms,
                        locale=locale,
                    )
                )
                return limit_res
            web_search_state["count"] = count + 1
            res = await cls.execute_tool(
                session,
                current_user,
                tool_name,
                tool_args,
                locale=locale,
                proposed_actions_sink=proposed_actions_sink,
                citations_sink=citations_sink,
            )
            res = cls._annotate_empty_tool_result(res)
            dur_ms = max(1, int((time.perf_counter() - t_start) * 1000))
            if norm_q:
                cache[norm_q] = res
            if allowed_urls_sink is not None:
                cls._extract_urls_from_obj(res, allowed_urls_sink)
                for c in citations_sink:
                    if c.url:
                        cls._extract_urls_from_obj(c.url, allowed_urls_sink)
            tool_trace.append(
                cls._summarize_tool_step(
                    tool_name=tool_name,
                    tool_args=tool_args,
                    res=res,
                    duration_ms=dur_ms,
                    locale=locale,
                )
            )
            return res

        res = await cls.execute_tool(
            session,
            current_user,
            tool_name,
            tool_args,
            locale=locale,
            proposed_actions_sink=proposed_actions_sink,
            citations_sink=citations_sink,
        )
        res = cls._annotate_empty_tool_result(res)
        dur_ms = max(1, int((time.perf_counter() - t_start) * 1000))
        if allowed_urls_sink is not None:
            cls._extract_urls_from_obj(res, allowed_urls_sink)
            for c in citations_sink:
                if c.url:
                    cls._extract_urls_from_obj(c.url, allowed_urls_sink)
        tool_trace.append(
            cls._summarize_tool_step(
                tool_name=tool_name,
                tool_args=tool_args,
                res=res,
                duration_ms=dur_ms,
                locale=locale,
            )
        )
        return res

    @staticmethod
    def _build_empty_reply_diagnostic(
        *,
        locale: str,
        provider: str,
        model: str,
        tool_calls_count: int,
        loop_meta: dict[str, Any],
    ) -> tuple[str, dict[str, Any]]:
        """Log and format a user-visible diagnostic message when the LLM yields no text."""
        is_de = str(locale).lower().startswith("de")
        finish_reason = str(loop_meta.get("finish_reason") or "").strip() or "empty"
        tool_limit_reached = bool(loop_meta.get("tool_limit_reached"))
        err_override = str(loop_meta.get("error_message") or "").strip()

        reason_parts: list[str] = []
        if tool_limit_reached:
            reason_parts.append("Tool-Limit erreicht" if is_de else "Tool limit reached")
        if finish_reason and finish_reason != "empty":
            reason_parts.append(f"finish_reason={finish_reason}")
        if err_override:
            reason_parts.append(err_override)
        if not reason_parts:
            reason_parts.append("Leere Modellantwort" if is_de else "Empty model response")
        reason_str = " / ".join(reason_parts)

        logger.warning(
            "Assistant returned empty reply: provider=%s model=%s finish_reason=%s tool_calls_count=%d tool_limit_reached=%s error_message=%s",
            provider,
            model,
            finish_reason,
            tool_calls_count,
            tool_limit_reached,
            reason_str,
        )

        user_msg = (
            f"Keine Textantwort vom Modell erhalten (Ursache: {reason_str})."
            if is_de
            else f"No text response received from the model (cause: {reason_str})."
        )
        debug_info: dict[str, Any] = {
            "provider": provider,
            "model": model,
            "finish_reason": finish_reason,
            "tool_calls_count": tool_calls_count,
            "error_message": reason_str,
            "tool_limit_reached": tool_limit_reached,
        }
        return user_msg, debug_info

    # -------------------------------------------------------- Provider Tool Loops

    @classmethod
    async def _run_openai_tool_loop(
        cls,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_runner: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        cfg: EffectiveLLMConfig,
    ) -> tuple[str, int, int, dict[str, Any]]:
        base = normalize_llm_base_url(cfg.base_url, fallback="http://localhost:1234/v1")
        if cls._http_transport_override is None and is_self_app_origin_url(base):
            raise RuntimeError(
                f"LLM_BASE_URL ({base}) points to Beaker's own HTTP server instead of an external LLM endpoint."
            )
        url = f"{base}/chat/completions" if not base.endswith("/chat/completions") else base
        eff_verify = resolve_llm_ssl_verify(cfg.verify_ssl, url)
        headers = {"Content-Type": "application/json"}
        if cfg.api_key and cfg.api_key != "not-needed":
            headers["Authorization"] = f"Bearer {cfg.api_key}"

        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]

        convo = list(messages)
        total_p = 0
        total_c = 0
        last_finish_reason = ""
        tool_limit_reached = False
        synthesis_attempted = False
        executed_any_tools = False

        async with httpx.AsyncClient(
            timeout=cfg.timeout_seconds,
            verify=eff_verify,
            transport=cls._http_transport_override,
        ) as client:
            async def _run_synthesis_call() -> str:
                nonlocal total_p, total_c, last_finish_reason, synthesis_attempted
                synthesis_attempted = True
                synth_convo = [*convo, {"role": "user", "content": SYNTHESIS_NUDGE_PROMPT}]
                synth_body: dict[str, Any] = {
                    "model": cfg.model,
                    "messages": synth_convo,
                    "temperature": 0.2,
                }
                s_resp = await client.post(url, headers=headers, json=synth_body)
                s_resp.raise_for_status()
                s_data = s_resp.json()
                s_usage = s_data.get("usage") or {}
                total_p += int(s_usage.get("prompt_tokens") or 0)
                total_c += int(s_usage.get("completion_tokens") or 0)
                s_first = (s_data.get("choices") or [{}])[0] or {}
                last_finish_reason = str(s_first.get("finish_reason") or last_finish_reason or "")
                s_msg = s_first.get("message") or {}
                return str(s_msg.get("content") or "")

            for _round in range(MAX_TOOL_ROUNDS + 1):
                is_synthesis_round = _round >= MAX_TOOL_ROUNDS
                body: dict[str, Any] = {
                    "model": cfg.model,
                    "messages": convo,
                    "temperature": 0.2,
                }
                if not is_synthesis_round and oai_tools:
                    body["tools"] = oai_tools
                    body["tool_choice"] = "auto"

                resp = await client.post(url, headers=headers, json=body)
                if resp.status_code == 400 and "tools" in body:
                    # Local model server without tool-calling support -> retry plain chat
                    body.pop("tools", None)
                    body.pop("tool_choice", None)
                    resp = await client.post(url, headers=headers, json=body)
                resp.raise_for_status()
                data = resp.json()

                usage = data.get("usage") or {}
                total_p += int(usage.get("prompt_tokens") or 0)
                total_c += int(usage.get("completion_tokens") or 0)

                first_choice = (data.get("choices") or [{}])[0] or {}
                last_finish_reason = str(first_choice.get("finish_reason") or "")
                choice = first_choice.get("message") or {}
                content_text = str(choice.get("content") or "")
                tool_calls = choice.get("tool_calls") or []

                if not tool_calls:
                    if content_text.strip():
                        return content_text, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": tool_limit_reached,
                            "synthesis_attempted": synthesis_attempted,
                        }
                    if (executed_any_tools or is_synthesis_round) and not synthesis_attempted:
                        synth_text = await _run_synthesis_call()
                        return synth_text, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": tool_limit_reached,
                            "synthesis_attempted": True,
                        }
                    return "", total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": tool_limit_reached,
                        "synthesis_attempted": synthesis_attempted,
                    }

                if is_synthesis_round:
                    tool_limit_reached = True
                    if content_text.strip():
                        return content_text, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": True,
                            "synthesis_attempted": synthesis_attempted,
                        }
                    synth_text = await _run_synthesis_call()
                    return synth_text, total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": True,
                        "synthesis_attempted": True,
                    }

                executed_any_tools = True
                convo.append(
                    {
                        "role": "assistant",
                        "content": content_text,
                        "tool_calls": tool_calls,
                    }
                )
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    t_name = str(fn.get("name") or "")
                    raw_arg_str = fn.get("arguments") or "{}"
                    try:
                        parsed_args = (
                            json.loads(raw_arg_str)
                            if isinstance(raw_arg_str, str)
                            else dict(raw_arg_str)
                        )
                    except Exception:
                        parsed_args = {}
                    tool_res = await tool_runner(t_name, parsed_args)
                    convo.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(tc.get("id") or uuid.uuid4().hex[:8]),
                            "name": t_name,
                            "content": json.dumps(tool_res, ensure_ascii=False, default=str),
                        }
                    )
                if _round == MAX_TOOL_ROUNDS - 1:
                    tool_limit_reached = True

        return "", total_p, total_c, {
            "finish_reason": last_finish_reason,
            "tool_limit_reached": tool_limit_reached,
            "synthesis_attempted": synthesis_attempted,
        }

    @staticmethod
    def _extract_gemini_text(resp: Any) -> str:
        """Extract non-thought text parts from a Gemini response without triggering `.text` non-text warnings."""
        cands = getattr(resp, "candidates", None) or []
        if cands:
            content = getattr(cands[0], "content", None)
            parts = getattr(content, "parts", None) or []
            if parts:
                return "".join(
                    str(getattr(p, "text", "") or "")
                    for p in parts
                    if isinstance(getattr(p, "text", None), str) and not bool(getattr(p, "thought", False))
                )
        return str(getattr(resp, "text", "") or "")

    @classmethod
    async def _run_gemini_tool_loop(
        cls,
        sys_prompt: str,
        turns: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_runner: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        cfg: EffectiveLLMConfig,
    ) -> tuple[str, int, int, dict[str, Any]]:
        from google import genai
        from google.genai import types

        http_opts = (
            None
            if cfg.verify_ssl
            else types.HttpOptions(
                client_args={"verify": False},
                async_client_args={"verify": False},
            )
        )
        client = genai.Client(api_key=cfg.api_key, http_options=http_opts)
        fn_decls = [
            types.FunctionDeclaration(
                name=t["name"],
                description=t["description"],
                parameters_json_schema=t["parameters"],
            )
            for t in tools
        ]
        contents: list[Any] = [
            types.Content(
                role="model" if m["role"] == "assistant" else "user",
                parts=[types.Part.from_text(text=str(m["content"]))],
            )
            for m in turns
        ]
        total_p = 0
        total_c = 0
        last_finish_reason = ""
        tool_limit_reached = False
        synthesis_attempted = False
        executed_any_tools = False

        async def _run_gemini_synthesis() -> str:
            nonlocal total_p, total_c, last_finish_reason, synthesis_attempted
            synthesis_attempted = True
            synth_contents = [
                *contents,
                types.Content(role="user", parts=[types.Part.from_text(text=SYNTHESIS_NUDGE_PROMPT)]),
            ]
            s_cfg = types.GenerateContentConfig(
                system_instruction=sys_prompt,
                temperature=0.2,
                tools=None,
            )
            s_resp = await client.aio.models.generate_content(
                model=cfg.model, contents=synth_contents, config=s_cfg
            )
            if getattr(s_resp, "usage_metadata", None):
                total_p += int(getattr(s_resp.usage_metadata, "prompt_token_count", 0) or 0)
                total_c += int(getattr(s_resp.usage_metadata, "candidates_token_count", 0) or 0)
            if getattr(s_resp, "candidates", None):
                last_finish_reason = str(getattr(s_resp.candidates[0], "finish_reason", "") or last_finish_reason)
            return cls._extract_gemini_text(s_resp)

        for _round in range(MAX_TOOL_ROUNDS + 1):
            is_synthesis_round = _round >= MAX_TOOL_ROUNDS
            gen_cfg = types.GenerateContentConfig(
                system_instruction=sys_prompt,
                temperature=0.2,
                tools=[types.Tool(function_declarations=fn_decls)] if not is_synthesis_round else None,
            )
            resp = await client.aio.models.generate_content(
                model=cfg.model, contents=contents, config=gen_cfg
            )
            if getattr(resp, "usage_metadata", None):
                total_p += int(getattr(resp.usage_metadata, "prompt_token_count", 0) or 0)
                total_c += int(getattr(resp.usage_metadata, "candidates_token_count", 0) or 0)
            if getattr(resp, "candidates", None):
                last_finish_reason = str(getattr(resp.candidates[0], "finish_reason", "") or "")
            fcalls = getattr(resp, "function_calls", None) or []
            text_out = cls._extract_gemini_text(resp)
            if not fcalls:
                if text_out.strip():
                    return text_out, total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": tool_limit_reached,
                        "synthesis_attempted": synthesis_attempted,
                    }
                if (executed_any_tools or is_synthesis_round) and not synthesis_attempted:
                    synth_text = await _run_gemini_synthesis()
                    return synth_text, total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": tool_limit_reached,
                        "synthesis_attempted": True,
                    }
                return "", total_p, total_c, {
                    "finish_reason": last_finish_reason,
                    "tool_limit_reached": tool_limit_reached,
                    "synthesis_attempted": synthesis_attempted,
                }
            if is_synthesis_round:
                tool_limit_reached = True
                if text_out.strip():
                    return text_out, total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": True,
                        "synthesis_attempted": synthesis_attempted,
                    }
                synth_text = await _run_gemini_synthesis()
                return synth_text, total_p, total_c, {
                    "finish_reason": last_finish_reason,
                    "tool_limit_reached": True,
                    "synthesis_attempted": True,
                }
            executed_any_tools = True
            if resp.candidates and resp.candidates[0].content:
                contents.append(resp.candidates[0].content)
            resp_parts = []
            for fc in fcalls:
                f_name = str(fc.name or "")
                f_args = dict(fc.args) if fc.args else {}
                res = await tool_runner(f_name, f_args)
                resp_parts.append(types.Part.from_function_response(name=f_name, response=res))
            contents.append(types.Content(role="user", parts=resp_parts))
            if _round == MAX_TOOL_ROUNDS - 1:
                tool_limit_reached = True
        return "", total_p, total_c, {
            "finish_reason": last_finish_reason,
            "tool_limit_reached": tool_limit_reached,
            "synthesis_attempted": synthesis_attempted,
        }

    @classmethod
    async def _run_anthropic_tool_loop(
        cls,
        sys_prompt: str,
        turns: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_runner: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        cfg: EffectiveLLMConfig,
    ) -> tuple[str, int, int, dict[str, Any]]:
        import anthropic

        http_client = httpx.AsyncClient(
            timeout=cfg.timeout_seconds,
            verify=bool(cfg.verify_ssl),
        )
        client = anthropic.AsyncAnthropic(
            api_key=cfg.api_key,
            timeout=cfg.timeout_seconds,
            http_client=http_client,
        )
        anth_tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in tools
        ]
        convo: list[dict[str, Any]] = [
            {"role": m["role"], "content": str(m["content"])} for m in turns
        ]
        total_p = 0
        total_c = 0
        last_finish_reason = ""
        tool_limit_reached = False
        synthesis_attempted = False
        executed_any_tools = False
        try:
            async def _run_anthropic_synthesis() -> str:
                nonlocal total_p, total_c, last_finish_reason, synthesis_attempted
                synthesis_attempted = True
                synth_convo = [*convo, {"role": "user", "content": SYNTHESIS_NUDGE_PROMPT}]
                s_resp = await client.messages.create(
                    model=cfg.model,
                    max_tokens=1200,
                    system=sys_prompt,
                    messages=synth_convo,  # type: ignore[arg-type]
                    tools=anthropic.NOT_GIVEN,  # type: ignore[arg-type]
                )
                if getattr(s_resp, "usage", None):
                    total_p += int(getattr(s_resp.usage, "input_tokens", 0) or 0)
                    total_c += int(getattr(s_resp.usage, "output_tokens", 0) or 0)
                last_finish_reason = str(getattr(s_resp, "stop_reason", "") or last_finish_reason)
                s_blocks = [
                    str(getattr(b, "text", ""))
                    for b in s_resp.content
                    if getattr(b, "type", "") == "text"
                ]
                return "\n".join(t for t in s_blocks if t)

            for _round in range(MAX_TOOL_ROUNDS + 1):
                is_synthesis_round = _round >= MAX_TOOL_ROUNDS
                resp = await client.messages.create(
                    model=cfg.model,
                    max_tokens=1200,
                    system=sys_prompt,
                    messages=convo,  # type: ignore[arg-type]
                    tools=anth_tools if not is_synthesis_round else anthropic.NOT_GIVEN,  # type: ignore[arg-type]
                )
                if getattr(resp, "usage", None):
                    total_p += int(getattr(resp.usage, "input_tokens", 0) or 0)
                    total_c += int(getattr(resp.usage, "output_tokens", 0) or 0)
                last_finish_reason = str(getattr(resp, "stop_reason", "") or "")
                tool_uses = [b for b in resp.content if getattr(b, "type", "") == "tool_use"]
                text_blocks = [
                    str(getattr(b, "text", ""))
                    for b in resp.content
                    if getattr(b, "type", "") == "text"
                ]
                text_out = "\n".join(t for t in text_blocks if t)
                if not tool_uses:
                    if text_out.strip():
                        return text_out, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": tool_limit_reached,
                            "synthesis_attempted": synthesis_attempted,
                        }
                    if (executed_any_tools or is_synthesis_round) and not synthesis_attempted:
                        synth_text = await _run_anthropic_synthesis()
                        return synth_text, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": tool_limit_reached,
                            "synthesis_attempted": True,
                        }
                    return "", total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": tool_limit_reached,
                        "synthesis_attempted": synthesis_attempted,
                    }
                if is_synthesis_round:
                    tool_limit_reached = True
                    if text_out.strip():
                        return text_out, total_p, total_c, {
                            "finish_reason": last_finish_reason,
                            "tool_limit_reached": True,
                            "synthesis_attempted": synthesis_attempted,
                        }
                    synth_text = await _run_anthropic_synthesis()
                    return synth_text, total_p, total_c, {
                        "finish_reason": last_finish_reason,
                        "tool_limit_reached": True,
                        "synthesis_attempted": True,
                    }
                executed_any_tools = True
                convo.append({"role": "assistant", "content": resp.content})
                tool_results = []
                for tu in tool_uses:
                    t_name = str(tu.name)
                    t_in = dict(tu.input) if isinstance(tu.input, dict) else {}
                    res = await tool_runner(t_name, t_in)
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tu.id,
                            "content": json.dumps(res, ensure_ascii=False, default=str),
                        }
                    )
                convo.append({"role": "user", "content": tool_results})
                if _round == MAX_TOOL_ROUNDS - 1:
                    tool_limit_reached = True
            return "", total_p, total_c, {
                "finish_reason": last_finish_reason,
                "tool_limit_reached": tool_limit_reached,
                "synthesis_attempted": synthesis_attempted,
            }
        finally:
            await http_client.aclose()

    @staticmethod
    async def _offline_tool_fallback(
        user_msg: str,
        tool_runner: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        *,
        locale: str = "en",
    ) -> str | None:
        """Offline heuristic fallback when no local/cloud LLM endpoint is reachable."""
        low = user_msg.lower()
        is_de = str(locale).lower().startswith("de")

        if any(k in low for k in ("help", "hilfe", "how do i", "wie kann ich", "guide", "anleitung")):
            help_res = await tool_runner("get_beaker_help", {"topic": user_msg})
            secs = help_res.get("sections") or []
            if secs:
                lines = [f"- **{s['section_title']}**: {s['excerpt']}" for s in secs[:3]]
                hdr = "Aus der lokalen Beaker-Hilfe:" if is_de else "From the local Beaker User Guide:"
                return hdr + "\n" + "\n".join(lines)

        know_res = await tool_runner("search_knowledge", {"query": user_msg, "limit": 4})
        inv_res = await tool_runner("search_inventory", {"query": user_msg, "limit": 5})

        parts: list[str] = []
        items = inv_res.get("items") or []
        if items:
            hdr = "**Gefundene Bestände:**" if is_de else "**Matching Inventory:**"
            rows = [
                f"- {it['name']} (`{it['code']}`): **{it['total_quantity']:g} {it['unit']}**"
                for it in items
            ]
            parts.append(hdr + "\n" + "\n".join(rows))

        hits = know_res.get("hits") or []
        if hits:
            hdr = "**Wissensdatenbank (FTS5):**" if is_de else "**Knowledge Base (FTS5):**"
            rows = [f"- [{h['source_type'].upper()}] **{h['title']}** — {h['snippet']}" for h in hits]
            parts.append(hdr + "\n" + "\n".join(rows))

        if parts:
            note = (
                "*(Offline-Direktsuche aktiv — LLM-Endpunkt aktuell nicht erreichbar)*"
                if is_de
                else "*(Offline direct tool search — configured LLM endpoint is currently unreachable)*"
            )
            return "\n\n".join(parts) + f"\n\n{note}"

        return None
