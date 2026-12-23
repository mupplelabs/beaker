"""Tests for Ask Beaker tool-loop safeguards, web_search dedup/limit, synthesis fallback, and empty-reply diagnostics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AssistantService, AuthService, CategoryResolverService, SettingsService
from app.services.assistant_service import MAX_TOOL_ROUNDS, MAX_WEB_SEARCHES_PER_TURN


@pytest.fixture(autouse=True)
def _reset_overrides():
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)
    yield
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)


async def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, locale: str = "de"):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("SECRET_KEY", "ask-beaker-loop-test-secret")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "true")
    monkeypatch.setenv("SEARXNG_URL", "http://searxng.test")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("DEFAULT_LOCALE", locale)
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_startup(session)
        await CategoryResolverService.seed_all_plugins(session)
    return create_app()


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "adminpass123"},
    )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_web_search_dedup_and_limit_forces_synthesis_without_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app = await _setup_app(tmp_path, monkeypatch, locale="en")

    llm_requests: list[dict[str, Any]] = []
    searx_queries: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "searxng.test":
            q = request.url.params.get("q", "")
            searx_queries.append(q)
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": f"Result for {q}", "url": f"https://example.com/{len(searx_queries)}", "content": "Details"}
                    ]
                },
            )
        if request.url.host == "llm.test":
            payload = json.loads(request.content.decode("utf-8"))
            llm_requests.append(payload)
            idx = len(llm_requests)
            # Rounds 1..MAX_TOOL_ROUNDS: model keeps requesting web_search (with duplicates & >3 queries)
            if "tools" in payload and idx <= MAX_TOOL_ROUNDS:
                queries_for_round = [
                    "NE555 datasheet",
                    "NE555   datasheet",  # duplicate after whitespace normalization
                    f"NE555 pinout {idx}",
                    f"NE555 voltage {idx}",
                ]
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": f"call_{idx}_{j}",
                                            "type": "function",
                                            "function": {
                                                "name": "web_search",
                                                "arguments": json.dumps({"query": q}),
                                            },
                                        }
                                        for j, q in enumerate(queries_for_round)
                                    ],
                                },
                            }
                        ],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 20},
                    },
                )
            # Final synthesis call has NO tools in payload
            assert "tools" not in payload
            assert "tool_choice" not in payload
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "NE555 operates from 4.5V to 16V based on the gathered search results.",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 30},
                },
            )
        return httpx.Response(404)

    AssistantService.set_test_overrides(http_transport=httpx.MockTransport(_mock_handler))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _login_admin(client)
        resp = await client.post(
            "/api/assistant/chat",
            json={"message": "What is the NE555 supply voltage?", "locale": "en"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "ok"
        assert "4.5V to 16V" in data["reply"]
        # SearXNG should have been hit at most MAX_WEB_SEARCHES_PER_TURN times (no 10x spam)
        assert len(searx_queries) == MAX_WEB_SEARCHES_PER_TURN
        # Final LLM call must be the synthesis call without tools
        assert len(llm_requests) == MAX_TOOL_ROUNDS + 1
        assert "tools" not in llm_requests[-1]

    await dispose_engine()


@pytest.mark.asyncio
async def test_empty_reply_runs_synthesis_and_returns_diagnostic_when_still_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app = await _setup_app(tmp_path, monkeypatch, locale="de")

    driver_calls: list[list[dict[str, Any]]] = []

    async def _empty_driver(messages, tools, tool_runner, llm_cfg):
        driver_calls.append(list(tools))
        if len(driver_calls) == 1:
            await tool_runner("search_inventory", {"query": "NE555"})
            return "   ", 40, 0
        # Synthesis fallback call receives tools=[] and still returns empty
        assert tools == []
        return "", 60, 0

    AssistantService.set_test_overrides(llm_driver=_empty_driver)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _login_admin(client)
        resp = await client.post(
            "/api/assistant/chat",
            json={"message": "Suche NE555", "locale": "de"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "error"
        assert len(driver_calls) == 2
        assert "Keine Textantwort vom Modell erhalten" in data["reply"]
        assert data["debug_info"]["provider"] == "openai_compatible"
        assert data["debug_info"]["model"] == "test-model"
        assert data["debug_info"]["tool_calls_count"] == 1
        assert data["debug_info"]["finish_reason"] == "empty"

        # Persisted history must keep status=error and debug_info
        hist_resp = await client.get("/api/assistant/history")
        assert hist_resp.status_code == 200
        msgs = hist_resp.json()["messages"]
        last_bot = [m for m in msgs if m["role"] == "assistant"][-1]
        assert last_bot["status"] == "error"
        assert last_bot["debug_info"]["tool_calls_count"] == 1

    await dispose_engine()


@pytest.mark.asyncio
async def test_empty_reply_recovers_when_synthesis_call_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    app = await _setup_app(tmp_path, monkeypatch, locale="en")

    driver_calls: list[list[dict[str, Any]]] = []

    async def _recovering_driver(messages, tools, tool_runner, llm_cfg):
        driver_calls.append(list(tools))
        if len(driver_calls) == 1:
            await tool_runner("search_inventory", {"query": "LM358"})
            return "", 35, 0
        assert tools == []
        return "Synthesized answer from tools.", 55, 18

    AssistantService.set_test_overrides(llm_driver=_recovering_driver)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await _login_admin(client)
        resp = await client.post(
            "/api/assistant/chat",
            json={"message": "Check LM358 stock", "locale": "en"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["status"] == "ok"
        assert data["reply"] == "Synthesized answer from tools."
        assert "debug_info" not in data
        assert len(driver_calls) == 2

    await dispose_engine()
