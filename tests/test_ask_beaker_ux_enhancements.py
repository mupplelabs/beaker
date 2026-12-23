"""Tests for Ask Beaker UX enhancements: copy icon, retry button, and persistent action card status."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import (
    AssistantService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    WikiIndexService,
)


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
    monkeypatch.setenv("SECRET_KEY", "ask-beaker-ux-test-secret")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", locale)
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


@pytest.mark.asyncio
async def test_action_card_status_persistence_and_conflict_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            loc = await InventoryService.create_location(session, name="Drawer B2")
            loc_id = loc.id
            assert loc_id is not None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            async def _driver(messages, tools, tool_runner, cfg):
                await tool_runner(
                    "propose_create_item",
                    {
                        "name": "NE555 Timer IC",
                        "plugin_type": "electronics",
                        "category_slug": "ics-semiconductors",
                        "quantity": 10,
                        "location_id": loc_id,
                    },
                )
                return ("Vorgeschlagen: NE555 Timer IC anlegen.", 10, 10)

            AssistantService.set_test_overrides(llm_driver=_driver)
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Lege 10x NE555 in Drawer B2 an"},
            )
            assert chat_resp.status_code == 200
            proposed = chat_resp.json()["proposed_actions"]
            assert len(proposed) == 1
            assert proposed[0]["status"] == "pending"
            token = proposed[0]["confirm_token"]

            # History initially shows pending
            hist_before = await client.get("/api/assistant/history")
            assert hist_before.status_code == 200
            bot_msgs = [m for m in hist_before.json()["messages"] if m["role"] == "assistant"]
            assert len(bot_msgs) == 1
            assert bot_msgs[0]["proposed_actions"][0]["status"] == "pending"

            # Confirm once -> 200 + executed
            confirm_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": token},
            )
            assert confirm_resp.status_code == 200
            confirm_data = confirm_resp.json()
            assert confirm_data["ok"] is True
            assert confirm_data["status"] == "executed"
            assert confirm_data["executed_at"]

            # History persists executed status, executed_at, result_message, result_url
            hist_after = await client.get("/api/assistant/history")
            assert hist_after.status_code == 200
            bot_msgs_after = [m for m in hist_after.json()["messages"] if m["role"] == "assistant"]
            persisted_act = bot_msgs_after[0]["proposed_actions"][0]
            assert persisted_act["status"] == "executed"
            assert persisted_act["executed_at"]
            assert "NE555 Timer IC" in (persisted_act.get("result_message") or "")
            assert (persisted_act.get("result_url") or "").startswith("/items/")

            # Second confirm -> 409 Conflict (server-side double-execution lock)
            reconfirm_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": token},
            )
            assert reconfirm_resp.status_code == 409

            # Cancel on already-executed action -> 409 Conflict
            cancel_resp = await client.post(
                "/api/assistant/cancel",
                json={"confirm_token": token},
            )
            assert cancel_resp.status_code == 409
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_action_card_cancel_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            loc = await InventoryService.create_location(session, name="Bin C3")
            loc_id = loc.id
            assert loc_id is not None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            async def _driver(messages, tools, tool_runner, cfg):
                await tool_runner(
                    "propose_create_item",
                    {
                        "name": "LM358 OpAmp",
                        "plugin_type": "electronics",
                        "category_slug": "ics-semiconductors",
                        "quantity": 5,
                        "location_id": loc_id,
                    },
                )
                return ("Vorgeschlagen: LM358 anlegen.", 10, 10)

            AssistantService.set_test_overrides(llm_driver=_driver)
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Lege 5x LM358 an"},
            )
            assert chat_resp.status_code == 200
            token = chat_resp.json()["proposed_actions"][0]["confirm_token"]

            cancel_resp = await client.post(
                "/api/assistant/cancel",
                json={"confirm_token": token},
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["status"] == "cancelled"

            hist_resp = await client.get("/api/assistant/history")
            assert hist_resp.status_code == 200
            bot_msgs = [m for m in hist_resp.json()["messages"] if m["role"] == "assistant"]
            assert bot_msgs[0]["proposed_actions"][0]["status"] == "cancelled"

            confirm_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": token},
            )
            assert confirm_resp.status_code == 400
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_ask_beaker_ui_copy_retry_and_executed_badge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _factory = await _setup_app(tmp_path, monkeypatch, locale="de")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            page_resp = await client.get("/inventory")
            assert page_resp.status_code == 200
            html = page_resp.text

            # Copy-to-clipboard SVG icon & localized labels
            assert 'data-testid="assistant-copy-btn"' in html
            assert 'stroke="currentColor"' in html
            assert 'stroke-width="1.75"' in html
            assert 'viewBox="0 0 24 24"' in html
            assert "In Zwischenablage kopieren" in html
            assert "Kopiert!" in html

            # Retry button after abort/error
            assert 'data-testid="assistant-retry-btn"' in html
            assert "Nochmal senden" in html
            assert "msg.status === 'aborted' || msg.status === 'error'" in html

            # Executed badge & cancel button on confirmation cards
            assert 'data-testid="assistant-action-executed"' in html
            assert 'data-testid="assistant-cancel-action-btn"' in html
            assert "Ausgeführt" in html
    finally:
        await dispose_engine()

    # Verify JS client logic has copyMessage, retryMessage, cancelAction, and 409 handling
    js_text = Path("app/static/js/beaker.js").read_text(encoding="utf-8")
    assert "copyMessage(" in js_text
    assert "retryMessage(" in js_text
    assert "cancelAction(" in js_text
    assert "/api/assistant/cancel" in js_text
    assert "resp.status === 409" in js_text


@pytest.mark.asyncio
async def test_ask_beaker_llm_unreachable_zero_offline_hits_returns_system_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import httpx
    from app.services.assistant_service import AssistantService

    app, _factory = await _setup_app(tmp_path, monkeypatch, locale="de")

    def _unreachable_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    AssistantService.set_test_overrides(
        http_transport=httpx.MockTransport(_unreachable_handler)
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            resp = await client.post(
                "/api/assistant/chat",
                json={"message": "hallo", "locale": "de"},
            )
            assert resp.status_code == 503
            payload = resp.json()
            assert payload["ok"] is False
            assert payload["error"] is True
            assert payload["error_type"] == "system_error"
            assert payload["code"] == "llm_unreachable"
            assert payload["status"] == "error"
            assert "nicht erreichbar" in payload["message"]

            hx_trigger = json.loads(resp.headers.get("HX-Trigger") or "{}")
            assert "beaker:system-error" in hx_trigger
            assert hx_trigger["beaker:system-error"]["code"] == "llm_unreachable"

            hist_resp = await client.get("/api/assistant/history")
            assert hist_resp.status_code == 200
            assert hist_resp.json()["messages"] == []

            page_resp = await client.get("/inventory")
            assert page_resp.status_code == 200
            html = page_resp.text
            assert "assistant-msg-error" in html
            assert "msg.status !== 'error' && msg.status !== 'aborted'" in html
            assert "assistant-error-msg" in html
    finally:
        AssistantService.set_test_overrides()
        await dispose_engine()


@pytest.mark.asyncio
async def test_ask_beaker_robot_icon_asset_and_placement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify the Ask Beaker robot SVG asset, currentColor support, and UI placement."""
    from app.services.icon_service import render_icon

    repo_root = Path(__file__).resolve().parents[1]
    svg_path = repo_root / "app" / "static" / "img" / "ask-beaker-robot.svg"
    assert svg_path.exists()
    svg_text = svg_path.read_text(encoding="utf-8")
    assert 'stroke="currentColor"' in svg_text
    assert 'fill="none"' in svg_text
    assert "#000000" not in svg_text

    bot_html = str(render_icon("bot", size=18))
    assert "bkr-icon-bot" in bot_html
    assert 'stroke="currentColor"' in bot_html
    assert "bkr-icon-bot" in str(render_icon("robot", size=24))

    css_text = (repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    assert ".ask-beaker-header-icon" in css_text
    assert ".assistant-bot-avatar" in css_text

    app, _factory = await _setup_app(tmp_path, monkeypatch, locale="de")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            asset_resp = await client.get("/static/img/ask-beaker-robot.svg")
            assert asset_resp.status_code == 200
            assert 'stroke="currentColor"' in asset_resp.text

            page_resp = await client.get("/inventory")
            assert page_resp.status_code == 200
            html = page_resp.text

            assert 'id="topbar-ask-beaker-btn"' in html
            assert 'id="ask-beaker-drawer-title"' in html
            assert "ask-beaker-header-icon" in html
            assert "assistant-bot-avatar" in html
            assert "bkr-icon-bot" in html
    finally:
        await dispose_engine()
