"""Tests for configurable quick_actions dashboard widget & customizer."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services.settings_service import SettingsService


@pytest.mark.asyncio
async def test_quick_actions_default_custom_and_plugin_disable(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BEAKER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()
    db_path = tmp_path / "test_qa.db"
    await configure_engine(f"sqlite+aiosqlite:///{db_path}")

    try:
        await init_db()
        session_factory = get_session_factory()
        test_app = create_app()
        transport = ASGITransport(app=test_app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # 1. Default quick_actions: 8 defaults shown, projects & restock omitted
            r0 = await ac.get("/")
            assert r0.status_code == 200
            html0 = r0.text
            for aid in (
                "electronics",
                "fasteners",
                "filament",
                "literature",
                "locations",
                "wiki",
                "scan_qr",
                "capture",
            ):
                assert f'data-quick-action-id="{aid}"' in html0
                assert f'data-quick-action-checkbox="{aid}"' in html0

            for opt_id in ("projects", "restock"):
                assert f'data-quick-action-id="{opt_id}"' not in html0
                assert f'data-quick-action-checkbox="{opt_id}"' in html0

            # 2. Save custom quick_actions config via form POST (hide literature & filament, enable projects & restock)
            layout_payload = {
                "preset": "custom",
                "pinned_tool_ids": ["resistor_decoder"],
                "widgets": [
                    {
                        "id": "quick_actions",
                        "visible": True,
                        "span": "full",
                        "config": {
                            "items": [
                                "electronics",
                                "fasteners",
                                "locations",
                                "projects",
                                "wiki",
                                "restock",
                                "scan_qr",
                                "capture",
                            ]
                        },
                    }
                ],
            }
            save_resp = await ac.post(
                "/dashboard/layout",
                data={"layout_json": json.dumps(layout_payload)},
                follow_redirects=False,
            )
            assert save_resp.status_code == 303

            r1 = await ac.get("/")
            assert r1.status_code == 200
            html1 = r1.text
            assert 'data-quick-action-id="literature"' not in html1
            assert 'data-quick-action-id="filament"' not in html1
            assert 'data-quick-action-id="projects"' in html1
            assert 'data-quick-action-id="restock"' in html1
            assert 'data-quick-action-id="electronics"' in html1

            # 3. API endpoint also returns and persists config.items (including empty list)
            api_get = await ac.get("/api/dashboard/layout")
            assert api_get.status_code == 200
            qa_entry = next(w for w in api_get.json()["layout"]["widgets"] if w["id"] == "quick_actions")
            assert qa_entry["config"]["items"] == [
                "electronics",
                "fasteners",
                "locations",
                "projects",
                "wiki",
                "restock",
                "scan_qr",
                "capture",
            ]

            # 4. Disabling a domain plugin in /admin (SettingsService) hides its quick_action & checkbox
            async with session_factory() as session:
                await SettingsService.set_plugin_enabled(session, domain="electronics", enabled=False)

            r2 = await ac.get("/")
            assert r2.status_code == 200
            assert 'data-quick-action-id="electronics"' not in r2.text
            assert 'data-quick-action-checkbox="electronics"' not in r2.text

            # 5. Empty items list is preserved (not reset to defaults)
            api_empty = await ac.post(
                "/api/dashboard/layout",
                json={
                    "preset": "custom",
                    "pinned_tool_ids": [],
                    "widgets": [
                        {
                            "id": "quick_actions",
                            "visible": True,
                            "span": "full",
                            "config": {"items": []},
                        }
                    ],
                },
            )
            assert api_empty.status_code == 200
            r3 = await ac.get("/")
            assert r3.status_code == 200
            assert 'data-quick-action-id="' not in r3.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()
