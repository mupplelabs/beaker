"""Remote MCP (Model Context Protocol) client service for Ask Beaker.

Supports only remote ``streamable_http`` and ``sse`` transports (no ``stdio``).
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx as httpx2
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import McpServer, utcnow
from app.services.auth_service import ALL_PERMISSIONS, CurrentUserContext
from app.services.settings_service import SECRET_MASK

ALLOWED_MCP_TRANSPORTS: tuple[str, ...] = ("streamable_http", "sse")
DEFAULT_MCP_CONNECT_TIMEOUT = 10.0
DEFAULT_MCP_CALL_TIMEOUT = 25.0

MCP_PERMISSION_CHOICES: tuple[str, ...] = (
    "item:read",
    "assistant:use",
    "wiki:read",
    "stock:adjust",
    "item:create",
    "item:update",
    "project:use",
    "hardware:trigger",
    "restock:manage",
    "system:admin",
)


def _slugify(value: str) -> str:
    raw = re.sub(r"[^a-z0-9_-]+", "_", (value or "").strip().lower())
    raw = re.sub(r"__+", "_", raw).strip("_-")
    return (raw or "mcp_server")[:64]


def _validate_url(url: str) -> str:
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("MCP server URL must be a valid http:// or https:// URL")
    return clean[:500]


def _validate_transport(transport: str) -> str:
    clean = (transport or "streamable_http").strip().lower()
    if clean not in ALLOWED_MCP_TRANSPORTS:
        raise ValueError(
            f"Unsupported MCP transport '{transport}'. Only streamable_http and sse are allowed."
        )
    return clean


def _validate_permission(min_permission: str) -> str:
    clean = (min_permission or "item:read").strip()
    if clean == "assistant:use" or clean in ALL_PERMISSIONS:
        return clean
    raise ValueError(f"Unknown permission '{min_permission}'")


def _normalize_schema(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"type": "object", "properties": {}}
    schema = dict(raw)
    if schema.get("type") != "object":
        schema["type"] = "object"
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    return schema


class McpClientService:
    """Manages remote MCP server configurations, tool discovery, and tool execution."""

    # Optional test hook: async context manager factory(server, timeout) -> ClientSession-like
    _session_factory_override: Any = None

    @classmethod
    def set_test_session_factory(cls, factory: Any) -> None:
        cls._session_factory_override = factory

    @staticmethod
    def mask_headers(headers: dict[str, str] | None) -> dict[str, str]:
        if not isinstance(headers, dict):
            return {}
        return {
            str(k): (SECRET_MASK if str(v).strip() else "")
            for k, v in headers.items()
            if str(k).strip()
        }

    @staticmethod
    def merge_headers(
        submitted: dict[str, str] | None,
        existing: dict[str, str] | None,
    ) -> dict[str, str]:
        prev = existing if isinstance(existing, dict) else {}
        out: dict[str, str] = {}
        for raw_k, raw_v in (submitted or {}).items():
            k = str(raw_k).strip()
            if not k:
                continue
            v = str(raw_v or "").strip()
            if v == SECRET_MASK and k in prev:
                out[k] = str(prev[k])
            elif v:
                out[k] = v
        return out

    @classmethod
    def serialize_server(
        cls,
        server: McpServer,
        *,
        mask_secrets: bool = True,
    ) -> dict[str, Any]:
        headers = dict(server.headers_json or {})
        if mask_secrets:
            headers = cls.mask_headers(headers)
        tools = list(server.cached_tools_json or [])
        return {
            "id": server.id,
            "name": server.name,
            "slug": server.slug,
            "enabled": bool(server.enabled),
            "transport": server.transport,
            "url": server.url,
            "verify_ssl": bool(server.verify_ssl),
            "headers_json": headers,
            "require_confirmation": bool(server.require_confirmation),
            "min_permission": server.min_permission or "item:read",
            "cached_tools_json": tools,
            "tools_count": len(tools),
            "last_status": server.last_status or ("disabled" if not server.enabled else "error"),
            "last_error": server.last_error,
            "last_checked_at": (
                server.last_checked_at.isoformat() if server.last_checked_at else None
            ),
            "updated_at": server.updated_at.isoformat() if server.updated_at else None,
        }

    @staticmethod
    def user_has_server_permission(
        current_user: CurrentUserContext,
        server: McpServer,
    ) -> bool:
        perm = (server.min_permission or "item:read").strip()
        if perm == "assistant:use":
            return current_user.has_any_permission("item:read", "wiki:read")
        return current_user.has_permission(perm)

    @staticmethod
    def parse_namespaced_tool(tool_name: str) -> tuple[str, str] | None:
        if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
            return None
        parts = tool_name.split("__", 2)
        if len(parts) != 3 or not parts[1] or not parts[2]:
            return None
        return parts[1], parts[2]

    @classmethod
    async def list_servers(cls, session: AsyncSession) -> list[McpServer]:
        stmt = select(McpServer).order_by(McpServer.name.asc(), McpServer.id.asc())
        return list((await session.execute(stmt)).scalars().all())

    @classmethod
    async def get_server(cls, session: AsyncSession, server_id: int) -> McpServer | None:
        return await session.get(McpServer, server_id)

    @classmethod
    async def get_server_by_slug(cls, session: AsyncSession, slug: str) -> McpServer | None:
        stmt = select(McpServer).where(McpServer.slug == slug.strip().lower())
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def _ensure_unique_slug(
        cls,
        session: AsyncSession,
        base_slug: str,
        *,
        exclude_id: int | None = None,
    ) -> str:
        candidate = base_slug
        idx = 2
        while True:
            stmt = select(McpServer).where(McpServer.slug == candidate)
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is None or (exclude_id is not None and existing.id == exclude_id):
                return candidate
            candidate = f"{base_slug[:58]}_{idx}"
            idx += 1

    @classmethod
    async def create_server(
        cls,
        session: AsyncSession,
        *,
        name: str,
        url: str,
        transport: str = "streamable_http",
        slug: str | None = None,
        enabled: bool = True,
        verify_ssl: bool = True,
        headers_json: dict[str, str] | None = None,
        require_confirmation: bool = True,
        min_permission: str = "item:read",
    ) -> McpServer:
        clean_name = (name or "").strip()[:120]
        if not clean_name:
            raise ValueError("MCP server name is required")
        clean_url = _validate_url(url)
        clean_transport = _validate_transport(transport)
        clean_perm = _validate_permission(min_permission)
        base_slug = _slugify(slug or clean_name)
        unique_slug = await cls._ensure_unique_slug(session, base_slug)
        clean_headers = cls.merge_headers(headers_json, {})

        server = McpServer(
            name=clean_name,
            slug=unique_slug,
            enabled=bool(enabled),
            transport=clean_transport,
            url=clean_url,
            verify_ssl=bool(verify_ssl),
            headers_json=clean_headers,
            require_confirmation=bool(require_confirmation),
            min_permission=clean_perm,
            cached_tools_json=[],
            last_status="disabled" if not enabled else "error",
            last_error=None,
            updated_at=utcnow(),
        )
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server

    @classmethod
    async def update_server(
        cls,
        session: AsyncSession,
        server_id: int,
        *,
        name: str,
        url: str,
        transport: str = "streamable_http",
        slug: str | None = None,
        enabled: bool = True,
        verify_ssl: bool = True,
        headers_json: dict[str, str] | None = None,
        require_confirmation: bool = True,
        min_permission: str = "item:read",
    ) -> McpServer:
        server = await session.get(McpServer, server_id)
        if server is None:
            raise ValueError("MCP server not found")
        clean_name = (name or "").strip()[:120]
        if not clean_name:
            raise ValueError("MCP server name is required")
        server.name = clean_name
        server.url = _validate_url(url)
        server.transport = _validate_transport(transport)
        server.verify_ssl = bool(verify_ssl)
        server.min_permission = _validate_permission(min_permission)
        if slug is not None and slug.strip():
            server.slug = await cls._ensure_unique_slug(
                session, _slugify(slug), exclude_id=server.id
            )
        server.enabled = bool(enabled)
        server.require_confirmation = bool(require_confirmation)
        if headers_json is not None:
            server.headers_json = cls.merge_headers(headers_json, server.headers_json)
        if not server.enabled:
            server.last_status = "disabled"
        elif server.last_status == "disabled":
            server.last_status = "connected" if server.cached_tools_json else "error"
        server.updated_at = utcnow()
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server

    @classmethod
    async def toggle_server(
        cls,
        session: AsyncSession,
        server_id: int,
        *,
        enabled: bool | None = None,
    ) -> McpServer:
        server = await session.get(McpServer, server_id)
        if server is None:
            raise ValueError("MCP server not found")
        new_enabled = (not server.enabled) if enabled is None else bool(enabled)
        server.enabled = new_enabled
        if not new_enabled:
            server.last_status = "disabled"
        elif server.last_error:
            server.last_status = "error"
        elif server.last_checked_at is not None:
            server.last_status = "connected"
        server.updated_at = utcnow()
        session.add(server)
        await session.commit()
        await session.refresh(server)
        return server

    @classmethod
    async def delete_server(cls, session: AsyncSession, server_id: int) -> bool:
        server = await session.get(McpServer, server_id)
        if server is None:
            return False
        await session.delete(server)
        await session.commit()
        return True

    @classmethod
    @asynccontextmanager
    async def _open_session(
        cls,
        server: McpServer,
        *,
        timeout: float = DEFAULT_MCP_CONNECT_TIMEOUT,
    ) -> AsyncIterator[Any]:
        if cls._session_factory_override is not None:
            async with cls._session_factory_override(server, timeout) as mock_sess:
                yield mock_sess
            return

        headers = {
            str(k): str(v)
            for k, v in (server.headers_json or {}).items()
            if str(k).strip() and str(v).strip()
        }
        transport = _validate_transport(server.transport)
        url = _validate_url(server.url)
        verify_ssl = bool(server.verify_ssl)

        if transport == "streamable_http":
            http_kwargs: dict[str, Any] = {
                "timeout": httpx2.Timeout(timeout),
                "verify": verify_ssl,
            }
            if headers:
                http_kwargs["headers"] = headers
            http_client = httpx2.AsyncClient(**http_kwargs)
            async with http_client:
                async with streamable_http_client(url, http_client=http_client) as streams:
                    read_stream, write_stream = streams[0], streams[1]
                    async with ClientSession(
                        read_stream,
                        write_stream,
                        read_timeout_seconds=timeout,
                    ) as mcp_session:
                        await asyncio.wait_for(mcp_session.initialize(), timeout=timeout)
                        yield mcp_session
        else:
            def _sse_http_factory(
                headers: dict[str, str] | None = None,
                timeout: httpx2.Timeout | None = None,
                auth: httpx2.Auth | None = None,
            ) -> httpx2.AsyncClient:
                kwargs: dict[str, Any] = {
                    "timeout": timeout or httpx2.Timeout(30.0, read=300.0),
                    "verify": verify_ssl,
                }
                if headers is not None:
                    kwargs["headers"] = headers
                if auth is not None:
                    kwargs["auth"] = auth
                return httpx2.AsyncClient(**kwargs)

            async with sse_client(
                url,
                headers=headers or None,
                timeout=timeout,
                sse_read_timeout=timeout,
                httpx_client_factory=_sse_http_factory,
            ) as streams:
                read_stream, write_stream = streams[0], streams[1]
                async with ClientSession(
                    read_stream,
                    write_stream,
                    read_timeout_seconds=timeout,
                ) as mcp_session:
                    await asyncio.wait_for(mcp_session.initialize(), timeout=timeout)
                    yield mcp_session

    @classmethod
    async def test_and_discover(
        cls,
        session: AsyncSession,
        server: McpServer,
        *,
        timeout: float = DEFAULT_MCP_CONNECT_TIMEOUT,
    ) -> dict[str, Any]:
        """Connect to remote MCP server, discover tools via list_tools(), and cache metadata."""
        try:
            async with cls._open_session(server, timeout=timeout) as mcp_session:
                res = await asyncio.wait_for(mcp_session.list_tools(), timeout=timeout)
            raw_tools = getattr(res, "tools", None) or []
            discovered: list[dict[str, Any]] = []
            for t in raw_tools:
                t_name = str(getattr(t, "name", "") or "").strip()
                if not t_name:
                    continue
                t_desc = str(getattr(t, "description", "") or "").strip()
                t_schema = _normalize_schema(getattr(t, "inputSchema", None))
                discovered.append(
                    {
                        "name": t_name,
                        "description": t_desc[:500],
                        "inputSchema": t_schema,
                    }
                )
            server.cached_tools_json = discovered
            server.last_status = "connected" if server.enabled else "disabled"
            server.last_error = None
            server.last_checked_at = utcnow()
            server.updated_at = utcnow()
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return {
                "ok": True,
                "status": server.last_status,
                "tools_count": len(discovered),
                "tools": discovered,
            }
        except Exception as exc:
            err_msg = str(exc).strip() or exc.__class__.__name__
            server.last_status = "error" if server.enabled else "disabled"
            server.last_error = err_msg[:500]
            server.last_checked_at = utcnow()
            server.updated_at = utcnow()
            session.add(server)
            await session.commit()
            await session.refresh(server)
            return {
                "ok": False,
                "status": server.last_status,
                "error": server.last_error,
                "tools_count": len(server.cached_tools_json or []),
            }

    @classmethod
    async def list_active_tools(
        cls,
        session: AsyncSession,
        current_user: CurrentUserContext,
    ) -> list[dict[str, Any]]:
        """Return enabled, RBAC-permitted MCP tools formatted for AssistantService."""
        stmt = (
            select(McpServer)
            .where(McpServer.enabled == True)  # noqa: E712
            .order_by(McpServer.name.asc())
        )
        servers = list((await session.execute(stmt)).scalars().all())
        tools_out: list[dict[str, Any]] = []
        for server in servers:
            if not cls.user_has_server_permission(current_user, server):
                continue
            for tool in server.cached_tools_json or []:
                if not isinstance(tool, dict):
                    continue
                raw_name = str(tool.get("name") or "").strip()
                if not raw_name:
                    continue
                desc = str(tool.get("description") or "").strip()
                full_desc = f"[MCP: {server.name}] {desc}".strip()
                if server.require_confirmation:
                    full_desc += " (Requires user confirmation card before execution.)"
                tools_out.append(
                    {
                        "name": f"mcp__{server.slug}__{raw_name}",
                        "description": full_desc[:500],
                        "parameters": _normalize_schema(tool.get("inputSchema")),
                    }
                )
        return tools_out

    @classmethod
    async def call_tool(
        cls,
        session: AsyncSession,
        server_slug: str,
        tool_name: str,
        arguments: dict[str, Any] | None,
        current_user: CurrentUserContext,
        *,
        timeout: float = DEFAULT_MCP_CALL_TIMEOUT,
    ) -> dict[str, Any]:
        """Execute a remote MCP tool call with RBAC check and timeout."""
        server = await cls.get_server_by_slug(session, server_slug)
        if server is None or not server.enabled:
            return {"ok": False, "error": "mcp_server_unavailable"}
        if not cls.user_has_server_permission(current_user, server):
            return {
                "ok": False,
                "error": "permission_denied",
                "required_permission": server.min_permission or "item:read",
            }

        args = arguments if isinstance(arguments, dict) else {}
        try:
            async with cls._open_session(server, timeout=timeout) as mcp_session:
                call_res = await asyncio.wait_for(
                    mcp_session.call_tool(tool_name, args),
                    timeout=timeout,
                )
        except Exception as exc:
            err_msg = str(exc).strip() or exc.__class__.__name__
            return {
                "ok": False,
                "server_slug": server.slug,
                "tool_name": tool_name,
                "error": err_msg[:500],
            }

        is_err = bool(getattr(call_res, "isError", False))
        structured = getattr(call_res, "structuredContent", None)
        content_items: list[Any] = []
        text_parts: list[str] = []
        for item in getattr(call_res, "content", None) or []:
            item_type = getattr(item, "type", "text")
            if hasattr(item, "text") and getattr(item, "text") is not None:
                txt = str(getattr(item, "text"))
                text_parts.append(txt)
                content_items.append({"type": item_type, "text": txt})
            elif hasattr(item, "model_dump"):
                content_items.append(item.model_dump())
            else:
                content_items.append(str(item))

        summary = "\n".join(text_parts).strip()
        if not summary and structured is not None:
            summary = json.dumps(structured, ensure_ascii=False, default=str)[:400]

        result_payload: dict[str, Any] = {
            "content": content_items,
        }
        if structured is not None:
            result_payload["structured"] = structured

        if is_err:
            return {
                "ok": False,
                "server_slug": server.slug,
                "tool_name": tool_name,
                "error": summary or "MCP tool returned an error",
                "result": result_payload,
            }

        return {
            "ok": True,
            "server_slug": server.slug,
            "tool_name": tool_name,
            "result": result_payload,
            "summary": summary[:500],
        }
