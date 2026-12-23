"""Tests for Remote HTTP/SSE MCP Client, /admin UI, RBAC, and Ask Beaker confirmation cards."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import McpServer, Role, User
from app.services import (
    AssistantService,
    AuthService,
    CategoryResolverService,
    CurrentUserContext,
    InventoryService,
    McpClientService,
    WikiIndexService,
)
from app.services.settings_service import SECRET_MASK


@dataclass
class _FakeMcpTool:
    name: str
    description: str
    inputSchema: dict[str, Any]


@dataclass
class _FakeListToolsResult:
    tools: list[_FakeMcpTool]


@dataclass
class _FakeTextContent:
    type: str
    text: str


@dataclass
class _FakeCallToolResult:
    content: list[_FakeTextContent]
    structuredContent: dict[str, Any] | None = None
    isError: bool = False


@pytest.fixture(autouse=True)
def _reset_overrides():
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)
    McpClientService.set_test_session_factory(None)
    yield
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)
    McpClientService.set_test_session_factory(None)


async def _setup_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_mcp_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("SECRET_KEY", "mcp-client-test-secret")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_startup(session)
        await CategoryResolverService.seed_all_plugins(session)
        await InventoryService.bootstrap_starter_taxonomy(session)
        await WikiIndexService.seed_system_categories(session)

    app = create_app()
    return app, factory


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/login",
        data={"username": "admin", "password": "adminpass123"},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)


@pytest.mark.asyncio
async def test_mcp_admin_crud_and_secret_masking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await _login_admin(client)

            # 1. Admin page renders MCP Servers section under ?tab=ai&sub=mcp
            admin_resp = await client.get("/admin?tab=ai&sub=mcp")
            assert admin_resp.status_code == 200
            assert "admin-mcp-servers-container" in admin_resp.text

            # 2. Reject stdio / non-HTTP URL
            bad_resp = await client.post(
                "/admin/mcp-servers",
                json={
                    "name": "Bad Stdio",
                    "transport": "stdio",
                    "url": "https://example.com/mcp",
                },
                headers={"Accept": "application/json"},
            )
            assert bad_resp.status_code == 422

            # 3. Create Streamable HTTP server with secret header
            create_resp = await client.post(
                "/admin/mcp-servers",
                json={
                    "name": "OctoPrint MCP",
                    "transport": "streamable_http",
                    "url": "https://octo.local/mcp",
                    "headers_json": {"Authorization": "Bearer super-secret-token"},
                    "require_confirmation": True,
                    "min_permission": "item:read",
                },
                headers={"Accept": "application/json"},
            )
            assert create_resp.status_code == 201
            srv_data = create_resp.json()["server"]
            srv_id = srv_data["id"]
            assert srv_data["slug"] == "octoprint_mcp"
            assert srv_data["headers_json"]["Authorization"] == SECRET_MASK

            # 4. Update with masked placeholder preserves original secret in DB
            upd_resp = await client.post(
                f"/admin/mcp-servers/{srv_id}",
                json={
                    "name": "OctoPrint MCP v2",
                    "transport": "sse",
                    "url": "https://octo.local/sse",
                    "headers_json": {"Authorization": SECRET_MASK},
                    "verify_ssl": False,
                    "require_confirmation": False,
                    "min_permission": "stock:adjust",
                },
                headers={"Accept": "application/json"},
            )
            assert upd_resp.status_code == 200
            assert upd_resp.json()["server"]["headers_json"]["Authorization"] == SECRET_MASK

            async with factory() as session:
                db_srv = await session.get(McpServer, srv_id)
                assert db_srv is not None
                assert db_srv.name == "OctoPrint MCP v2"
                assert db_srv.transport == "sse"
                assert db_srv.headers_json["Authorization"] == "Bearer super-secret-token"
                assert db_srv.verify_ssl is False
                assert db_srv.require_confirmation is False
                assert db_srv.min_permission == "stock:adjust"

            # 5. Toggle & delete
            tog_resp = await client.post(
                f"/admin/mcp-servers/{srv_id}/toggle",
                headers={"Accept": "application/json"},
            )
            assert tog_resp.status_code == 200
            assert tog_resp.json()["server"]["enabled"] is False
            assert tog_resp.json()["server"]["last_status"] == "disabled"

            del_resp = await client.delete(
                f"/admin/mcp-servers/{srv_id}",
                headers={"Accept": "application/json"},
            )
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted"] is True
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_mcp_tool_discovery_and_offline_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await _login_admin(client)
            create_resp = await client.post(
                "/admin/mcp-servers",
                json={
                    "name": "Lab Tools",
                    "transport": "streamable_http",
                    "url": "https://lab.local/mcp",
                },
                headers={"Accept": "application/json"},
            )
            srv_id = create_resp.json()["server"]["id"]

            class _GoodSession:
                async def list_tools(self):
                    return _FakeListToolsResult(
                        tools=[
                            _FakeMcpTool(
                                name="get_printer_temp",
                                description="Read nozzle temperature",
                                inputSchema={
                                    "type": "object",
                                    "properties": {"printer": {"type": "string"}},
                                    "required": ["printer"],
                                },
                            )
                        ]
                    )

            @asynccontextmanager
            async def _good_factory(_server, _timeout):
                yield _GoodSession()

            McpClientService.set_test_session_factory(_good_factory)
            test_resp = await client.post(
                f"/admin/mcp-servers/{srv_id}/test",
                headers={"Accept": "application/json"},
            )
            assert test_resp.status_code == 200
            payload = test_resp.json()
            assert payload["ok"] is True
            assert payload["tools_count"] == 1
            assert payload["server"]["last_status"] == "connected"
            assert payload["server"]["cached_tools_json"][0]["name"] == "get_printer_temp"

            # HTMX partial response for /test renders without error
            htmx_test_resp = await client.post(
                f"/admin/mcp-servers/{srv_id}/test",
                headers={"HX-Request": "true"},
            )
            assert htmx_test_resp.status_code == 200
            assert "admin-mcp-servers-container" in htmx_test_resp.text

            # Offline / timeout fallback records error cleanly without raising
            @asynccontextmanager
            async def _fail_factory(_server, _timeout):
                raise ConnectionError("Connection refused")
                yield  # pragma: no cover

            McpClientService.set_test_session_factory(_fail_factory)
            fail_resp = await client.post(
                f"/admin/mcp-servers/{srv_id}/test",
                headers={"Accept": "application/json"},
            )
            assert fail_resp.status_code == 200
            fail_payload = fail_resp.json()
            assert fail_payload["ok"] is False
            assert fail_payload["server"]["last_status"] == "error"
            assert "Connection refused" in (fail_payload["server"]["last_error"] or "")
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_mcp_rbac_filtering_and_confirmation_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    transport = ASGITransport(app=app)
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    class _ExecSession:
        async def list_tools(self):
            return _FakeListToolsResult(
                tools=[
                    _FakeMcpTool(
                        name="set_relay",
                        description="Toggle workshop relay",
                        inputSchema={
                            "type": "object",
                            "properties": {"state": {"type": "string"}},
                            "required": ["state"],
                        },
                    )
                ]
            )

        async def call_tool(self, name: str, arguments: dict[str, Any]):
            executed_calls.append((name, arguments))
            return _FakeCallToolResult(
                content=[_FakeTextContent(type="text", text=f"Relay set to {arguments.get('state')}")]
            )

    @asynccontextmanager
    async def _exec_factory(_server, _timeout):
        yield _ExecSession()

    McpClientService.set_test_session_factory(_exec_factory)

    try:
        async with factory() as session:
            # Create one confirmation-gated server (item:read) and one admin-only auto server
            s_confirm = await McpClientService.create_server(
                session,
                name="Workshop Relay",
                url="https://relay.local/mcp",
                require_confirmation=True,
                min_permission="item:read",
            )
            await McpClientService.test_and_discover(session, s_confirm)

            s_admin = await McpClientService.create_server(
                session,
                name="Admin Infra",
                url="https://infra.local/mcp",
                require_confirmation=False,
                min_permission="system:admin",
            )
            s_admin.cached_tools_json = [
                {
                    "name": "restart_svc",
                    "description": "Restart service",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
            s_admin.last_status = "connected"
            session.add(s_admin)
            await session.commit()

            # Create a guest user with only item:read
            guest_role = (
                await session.execute(select(Role).where(Role.name == "guest"))
            ).scalar_one()
            guest = User(
                username="guest_mcp",
                display_name="Guest MCP",
                password_hash=AuthService.hash_secret("guestpass123"),
                role_id=guest_role.id,
                is_active=True,
            )
            session.add(guest)
            await session.commit()
            guest_ctx = CurrentUserContext(user=guest, role=guest_role, auth_method="password")
            assert guest_ctx is not None

            # Guest sees only mcp__workshop_relay__set_relay, NOT mcp__admin_infra__restart_svc
            guest_tools = await McpClientService.list_active_tools(session, guest_ctx)
            guest_names = [t["name"] for t in guest_tools]
            assert "mcp__workshop_relay__set_relay" in guest_names
            assert "mcp__admin_infra__restart_svc" not in guest_names

            # Direct RBAC check denies guest from calling admin_infra
            denied = await McpClientService.call_tool(
                session, "admin_infra", "restart_svc", {}, guest_ctx
            )
            assert denied["ok"] is False
            assert denied["error"] == "permission_denied"

        # Now test confirmation card flow via /api/assistant/chat + /confirm + /cancel
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await _login_admin(client)

            async def _driver_confirm(messages, tools, tool_runner, cfg):
                tool_names = [t["name"] for t in tools]
                assert "mcp__workshop_relay__set_relay" in tool_names
                assert "mcp__admin_infra__restart_svc" in tool_names
                res = await tool_runner("mcp__workshop_relay__set_relay", {"state": "on"})
                assert res["status"] == "awaiting_user_confirmation"
                return "Confirm relay action below.", 10, 5

            AssistantService.set_test_overrides(llm_driver=_driver_confirm)
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Turn on workshop relay"},
            )
            assert chat_resp.status_code == 200
            actions = chat_resp.json()["proposed_actions"]
            assert len(actions) == 1
            assert actions[0]["action_type"] == "mcp_call_tool"
            assert actions[0]["status"] == "pending"
            assert len(executed_calls) == 0  # Not executed before confirmation!

            # Confirm executes the MCP tool and marks status=executed
            conf_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": actions[0]["confirm_token"]},
            )
            assert conf_resp.status_code == 200
            assert conf_resp.json()["status"] == "executed"
            assert executed_calls == [("set_relay", {"state": "on"})]

            # Cancel flow marks status=cancelled without executing
            chat_resp2 = await client.post(
                "/api/assistant/chat",
                json={"message": "Turn on workshop relay again"},
            )
            tok2 = chat_resp2.json()["proposed_actions"][0]["confirm_token"]
            cancel_resp = await client.post(
                "/api/assistant/cancel",
                json={"confirm_token": tok2},
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["status"] == "cancelled"
            assert len(executed_calls) == 1

            # Non-confirmation server (require_confirmation=False) executes inline
            async def _driver_auto(messages, tools, tool_runner, cfg):
                res = await tool_runner("mcp__admin_infra__restart_svc", {})
                assert res["ok"] is True
                return "Restarted.", 10, 5

            AssistantService.set_test_overrides(llm_driver=_driver_auto)
            auto_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Restart infra"},
            )
            assert auto_resp.status_code == 200
            assert auto_resp.json()["proposed_actions"] == []
            assert len(executed_calls) == 2
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_mcp_confirm_persists_tool_result_and_runs_followup_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Confirming an MCP card persists role='tool', triggers a follow-up LLM turn, and avoids re-proposing on 'und?'."""
    from sqlmodel import select
    from app.models import AssistantMessage

    app, factory = await _setup_app(tmp_path, monkeypatch)
    transport = ASGITransport(app=app)
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    class _SensorSession:
        async def list_tools(self):
            return _FakeListToolsResult(
                tools=[
                    _FakeMcpTool(
                        name="read_sensors",
                        description="Read lab temperature sensors",
                        inputSchema={
                            "type": "object",
                            "properties": {"zone": {"type": "string"}},
                            "required": ["zone"],
                        },
                    )
                ]
            )

        async def call_tool(self, name: str, arguments: dict[str, Any]):
            executed_calls.append((name, arguments))
            return _FakeCallToolResult(
                content=[
                    _FakeTextContent(
                        type="text",
                        text='{"zone": "bench", "temp_c": 23.4, "humidity": 44}',
                    )
                ]
            )

    @asynccontextmanager
    async def _sensor_factory(_server, _timeout):
        yield _SensorSession()

    McpClientService.set_test_session_factory(_sensor_factory)

    try:
        async with factory() as session:
            srv = await McpClientService.create_server(
                session,
                name="Lab Sensors",
                url="https://sensors.local/mcp",
                require_confirmation=True,
                min_permission="item:read",
            )
            await McpClientService.test_and_discover(session, srv)

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            await _login_admin(client)

            seen_rounds: list[list[dict[str, Any]]] = []

            async def _smart_driver(messages, tools, tool_runner, cfg):
                seen_rounds.append(list(messages))
                tool_msgs = [m for m in messages if m.get("role") == "tool"]
                if not tool_msgs:
                    res = await tool_runner("mcp__lab_sensors__read_sensors", {"zone": "bench"})
                    assert res["status"] == "awaiting_user_confirmation"
                    return "Bitte bestätige die Sensorabfrage.", 12, 6

                # Follow-up turn (or subsequent 'und?'): sees the persisted tool result and does NOT re-call the tool!
                last_tool = tool_msgs[-1]
                assert "23.4" in str(last_tool.get("content") or "")
                last_user = [m for m in messages if m.get("role") == "user"]
                if last_user and last_user[-1].get("content") == "und?":
                    return "Die bereits gemessene Temperatur auf der Bench beträgt 23,4 °C (44 % Luftfeuchte).", 15, 10
                return "Die aktuelle Temperatur an der Bench liegt bei 23,4 °C und 44 % Luftfeuchte.", 14, 9

            AssistantService.set_test_overrides(llm_driver=_smart_driver)

            # 1. Initial chat proposes the MCP tool confirmation card
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Wie warm ist es an der Bench?"},
            )
            assert chat_resp.status_code == 200
            proposed = chat_resp.json()["proposed_actions"]
            assert len(proposed) == 1
            assert proposed[0]["status"] == "pending"
            assert executed_calls == []
            assert len(seen_rounds) == 1

            # 2. Confirm executes MCP tool, persists role='tool', and automatically runs follow-up LLM turn
            conf_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": proposed[0]["confirm_token"]},
            )
            assert conf_resp.status_code == 200
            conf_data = conf_resp.json()
            assert conf_data["status"] == "executed"
            assert executed_calls == [("read_sensors", {"zone": "bench"})]
            assert len(seen_rounds) == 2  # Follow-up LLM call ran automatically!

            followup_msg = conf_data.get("followup_message")
            assert followup_msg is not None
            assert followup_msg["role"] == "assistant"
            assert "23,4 °C" in followup_msg["content"]
            assert followup_msg["proposed_actions"] == []

            # 3. DB contains role='tool' message, while /api/assistant/history hides raw tool rows from UI
            async with factory() as session:
                db_rows = (
                    await session.execute(
                        select(AssistantMessage).order_by(AssistantMessage.id.asc())
                    )
                ).scalars().all()
                tool_rows = [r for r in db_rows if r.role == "tool"]
                assert len(tool_rows) == 1
                assert "23.4" in tool_rows[0].content

            hist_resp = await client.get("/api/assistant/history")
            assert hist_resp.status_code == 200
            ui_msgs = hist_resp.json()["messages"]
            assert all(m["role"] in ("user", "assistant") for m in ui_msgs)
            assert "23,4 °C" in ui_msgs[-1]["content"]

            # 4. Subsequent user question 'und?' sees the tool result in history and does NOT re-propose the tool
            und_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "und?"},
            )
            assert und_resp.status_code == 200
            und_data = und_resp.json()
            assert und_data["proposed_actions"] == []
            assert "23,4 °C" in und_data["reply"]
            assert len(executed_calls) == 1
            assert len(seen_rounds) == 3

            # 5. Verify Gemini/Anthropic text-only tool formatting converts role='tool' cleanly
            gemini_msgs = AssistantService._build_llm_history_messages(
                [
                    {"role": "user", "content": "Check bench"},
                    {"role": "assistant", "content": "Confirm"},
                    {
                        "role": "tool",
                        "content": '{"temp_c": 23.4}',
                        "tool_calls_json": {"name": "mcp__lab_sensors__read_sensors"},
                    },
                ],
                provider="gemini",
            )
            assert gemini_msgs[-1]["role"] == "user"
            assert "Already executed tool result" in gemini_msgs[-1]["content"]
            assert "23.4" in gemini_msgs[-1]["content"]
    finally:
        await dispose_engine()
