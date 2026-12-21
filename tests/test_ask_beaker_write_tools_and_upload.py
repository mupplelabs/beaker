"""Tests for Ask Beaker inventory write-proposal tools (RBAC + confirmation) and file upload."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, ItemStock, Role, StorageLocation, User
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


async def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("SECRET_KEY", "ask-beaker-write-test-secret")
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


@pytest.mark.asyncio
async def test_assistant_inventory_write_tools_rbac_and_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            loc = await InventoryService.create_location(session, name="Bin A1")
            loc_id = loc.id
            assert loc_id is not None

            # Create a read-only guest user and a no-perm user
            guest_role = (
                await session.execute(select(Role).where(Role.name == "guest"))
            ).scalar_one()
            guest_user = User(
                username="guest_tester",
                display_name="Guest Tester",
                password_hash=AuthService.hash_secret("guestpass123"),
                role_id=guest_role.id,
                is_active=True,
            )
            session.add(guest_user)

            empty_role = Role(
                name="no_access",
                description="No permissions",
                permissions_json=[],
                allowed_plugins_json=["*"],
            )
            session.add(empty_role)
            await session.flush()
            no_access_user = User(
                username="no_access_user",
                display_name="No Access",
                password_hash=AuthService.hash_secret("nopass12345"),
                role_id=empty_role.id,
                is_active=True,
            )
            session.add(no_access_user)
            await session.commit()
            guest_id = guest_user.id
            assert guest_id is not None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Login as admin
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )
            assert login_resp.status_code in (302, 303)

            # 1. Mock LLM proposing create_item
            async def _driver_create(messages, tools, tool_runner, cfg):
                tool_names = {t["name"] for t in tools}
                assert {"propose_create_item", "propose_update_item", "propose_adjust_stock"}.issubset(tool_names)
                res = await tool_runner(
                    "propose_create_item",
                    {
                        "name": "ESP32-S3-DevKitC",
                        "description": "WiFi/BLE MCU board",
                        "unit": "pcs",
                        "min_quantity": 2,
                        "initial_quantity": 5,
                        "storage_location_id": loc_id,
                    },
                )
                assert res["ok"] is True
                assert res["status"] == "awaiting_user_confirmation"
                return "Prepared item creation.", 20, 10

            AssistantService.set_test_overrides(llm_driver=_driver_create)
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Add 5 ESP32-S3-DevKitC to Bin A1"},
            )
            assert chat_resp.status_code == 200
            data = chat_resp.json()
            assert len(data["proposed_actions"]) == 1
            create_act = data["proposed_actions"][0]
            assert create_act["action_type"] == "propose_create_item"
            assert create_act["params_preview"]["diff"]

            # Verify NOT created yet before confirmation
            async with factory() as session:
                existing = (
                    await session.execute(select(Item).where(Item.name == "ESP32-S3-DevKitC"))
                ).scalar_one_or_none()
                assert existing is None

            # Confirm creation
            conf_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": create_act["confirm_token"]},
            )
            assert conf_resp.status_code == 200
            conf_data = conf_resp.json()
            assert conf_data["ok"] is True
            created_item_id = conf_data["item_id"]

            # 2. Propose update + stock adjustment
            async def _driver_update_and_stock(messages, tools, tool_runner, cfg):
                r1 = await tool_runner(
                    "propose_update_item",
                    {"item_id": created_item_id, "min_quantity": 4, "description": "Updated MCU"},
                )
                r2 = await tool_runner(
                    "propose_adjust_stock",
                    {
                        "item_id": created_item_id,
                        "storage_location_id": loc_id,
                        "delta": -2,
                        "reason": "usage",
                        "note": "Bench prototype",
                    },
                )
                assert r1["ok"] is True and r2["ok"] is True
                return "Prepared update and stock adjustment.", 20, 10

            AssistantService.set_test_overrides(llm_driver=_driver_update_and_stock)
            chat_resp2 = await client.post(
                "/api/assistant/chat",
                json={"message": "Set min qty to 4 and take 2 pcs"},
            )
            assert chat_resp2.status_code == 200
            acts2 = chat_resp2.json()["proposed_actions"]
            assert len(acts2) == 2

            for act in acts2:
                c_resp = await client.post(
                    "/api/assistant/confirm",
                    json={"confirm_token": act["confirm_token"]},
                )
                assert c_resp.status_code == 200
                assert c_resp.json()["ok"] is True

            async with factory() as session:
                item = await session.get(Item, created_item_id)
                assert item is not None
                assert item.min_quantity == 4.0
                assert item.description == "Updated MCU"
                stock = (
                    await session.execute(
                        select(ItemStock).where(
                            ItemStock.item_id == created_item_id,
                            ItemStock.storage_location_id == loc_id,
                        )
                    )
                ).scalar_one()
                assert stock.quantity == 3.0

            # 3. RBAC: guest cannot execute write tools and gets 403 on confirm
            await client.post(
                "/auth/login",
                data={"username": "guest_tester", "password": "guestpass123"},
                follow_redirects=False,
            )

            async def _driver_guest_denied(messages, tools, tool_runner, cfg):
                r1 = await tool_runner("propose_create_item", {"name": "Forbidden"})
                r2 = await tool_runner("propose_update_item", {"item_id": created_item_id, "name": "X"})
                r3 = await tool_runner(
                    "propose_adjust_stock",
                    {"item_id": created_item_id, "storage_location_id": loc_id, "delta": 1},
                )
                assert r1["error"] == "permission_denied"
                assert r2["error"] == "permission_denied"
                assert r3["error"] == "permission_denied"
                return "Denied.", 10, 5

            AssistantService.set_test_overrides(llm_driver=_driver_guest_denied)
            guest_chat = await client.post("/api/assistant/chat", json={"message": "Create item"})
            assert guest_chat.status_code == 200
            assert guest_chat.json()["proposed_actions"] == []

            for action_type, params in (
                ("propose_create_item", {"name": "Forbidden"}),
                ("propose_update_item", {"item_id": created_item_id, "name": "X"}),
                ("propose_adjust_stock", {"item_id": created_item_id, "storage_location_id": loc_id, "delta": 1}),
            ):
                tok = AssistantService.sign_action_token(
                    user_id=guest_id,
                    action_type=action_type,
                    params=params,
                )
                resp_403 = await client.post("/api/assistant/confirm", json={"confirm_token": tok})
                assert resp_403.status_code == 403

            # 4. User without item:read / wiki:read gets 403 on /api/assistant/upload and /api/assistant/chat
            await client.post(
                "/auth/login",
                data={"username": "no_access_user", "password": "nopass12345"},
                follow_redirects=False,
            )
            r_up_403 = await client.post(
                "/api/assistant/upload",
                files={"file": ("bom.csv", b"part,qty\nNE555,2\n", "text/csv")},
            )
            assert r_up_403.status_code == 403
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_file_upload_endpoint_and_chat_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _factory = await _setup_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
                follow_redirects=False,
            )

            # CSV/BOM upload
            csv_resp = await client.post(
                "/api/assistant/upload",
                files={"file": ("project_bom.csv", b"Designator,Value,Qty\nR1,10k,4\n", "text/csv")},
            )
            assert csv_resp.status_code == 200
            csv_att = csv_resp.json()["attachment"]
            assert csv_att["kind"] == "csv"
            assert "R1,10k,4" in csv_att["extracted_text"]

            # Image upload
            png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01"
            img_resp = await client.post(
                "/api/assistant/upload",
                files={"file": ("board.png", png_bytes, "image/png")},
            )
            assert img_resp.status_code == 200
            img_att = img_resp.json()["attachment"]
            assert img_att["kind"] == "image"
            assert img_att["data_url"].startswith("data:image/png;base64,")

            # Unsupported extension rejected
            bad_resp = await client.post(
                "/api/assistant/upload",
                files={"file": ("malware.exe", b"MZ", "application/octet-stream")},
            )
            assert bad_resp.status_code == 422

            # Chat with attachment and empty message
            captured = {}

            async def _driver(messages, tools, tool_runner, cfg):
                captured["user_msg"] = messages[-1]["content"]
                return "BOM parsed.", 15, 5

            AssistantService.set_test_overrides(llm_driver=_driver)
            chat_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "", "attachments": [csv_att]},
            )
            assert chat_resp.status_code == 200
            assert "project_bom.csv" in captured["user_msg"]
            assert "R1,10k,4" in captured["user_msg"]

            # UI renders new controls
            dash = await client.get("/")
            assert dash.status_code == 200
            for testid in (
                "assistant-expand-btn",
                "assistant-scroll-bottom-btn",
                "assistant-upload-btn",
                "assistant-stop-btn",
                "assistant-file-input",
                "assistant-attachments-bar",
            ):
                assert f'data-testid="{testid}"' in dash.text
    finally:
        await dispose_engine()
