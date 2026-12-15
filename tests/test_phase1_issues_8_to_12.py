from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AiUsageLog
from app.services import AiJobService, AuthService, InventoryService, LLMService
from app.services.llm_service import TokenUsageMetrics, _provider_token_usage


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    await AiJobService.clear_all_jobs()
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_issues_8_12.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


async def test_issue8_dashboard_buttons_deduplicated_and_analyze_starts_job(
    client: AsyncClient,
) -> None:
    preset_resp = await client.post(
        "/dashboard/layout/preset",
        data={"preset": "intake_kiosk"},
        follow_redirects=False,
    )
    assert preset_resp.status_code == 303

    dash = await client.get("/")
    assert dash.status_code == 200
    html = dash.text

    # Topbar has single Scan QR trigger button (+ quick_actions widget Scan QR button in modular grid)
    header_html = html[: html.index("</header>")]
    assert header_html.count("$dispatch('open-qr-modal')") == 1
    assert 'id="capture-analyze-form"' in html
    assert 'id="dashboard-quick-capture-form"' not in html
    assert 'action="/items/capture/jobs"' in html

    async def _fast_llm(*_args, **_kwargs):
        _provider_token_usage.set(
            TokenUsageMetrics(prompt_tokens=180, completion_tokens=65, total_tokens=245)
        )
        return {
            "components": [
                {
                    "component_class": "board",
                    "suggested_name": "ESP32-DevKitC-32E",
                    "description": "Wi-Fi & BLE development board",
                    "category_path": ["Electronics", "Development Boards"],
                    "quantity": 2,
                    "ymin": 0.1,
                    "xmin": 0.1,
                    "ymax": 0.9,
                    "xmax": 0.9,
                    "mpn": "ESP32-DEVKITC-32E",
                    "manufacturer": "Espressif",
                    "package": "Module",
                    "confidence": 0.96,
                }
            ]
        }

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_fast_llm):
        post_resp = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "2x ESP32-DevKitC-32E", "storage_location_id": ""},
            follow_redirects=False,
        )
        assert post_resp.status_code == 303
        redirect_target = post_resp.headers["location"]
        assert redirect_target.startswith("/items/capture?job_id=")

        job_id = redirect_target.split("job_id=", 1)[1]
        job = AiJobService.get_job(job_id)
        assert job is not None and job.task is not None
        await job.task

    cap_page = await client.get(redirect_target)
    assert cap_page.status_code == 200
    assert "ESP32-DevKitC-32E" in cap_page.text
    assert "245 tok" in cap_page.text


async def test_issue9_location_and_item_crud_with_stock_safety_and_rbac(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Create parent cabinet + child shelf + bin
    cab = (await client.post("/api/locations", json={"name": "Cabinet 1"})).json()
    shelf = (
        await client.post(
            "/api/locations",
            json={"name": "Shelf A", "parent_id": cab["id"], "description": "Top shelf"},
        )
    ).json()
    sub_bin = (
        await client.post(
            "/api/locations",
            json={"name": "Bin 01", "parent_id": shelf["id"]},
        )
    ).json()

    # 2. Edit location metadata & verify cycle prevention (cannot move Cabinet 1 inside Bin 01)
    cycle_resp = await client.put(
        f"/api/locations/{cab['id']}",
        json={"name": "Cabinet 1", "parent_id": sub_bin["id"]},
    )
    assert cycle_resp.status_code == 400

    upd_loc = await client.put(
        f"/api/locations/{shelf['id']}",
        json={"name": "Shelf A-Updated", "parent_id": cab["id"], "description": "ESD safe"},
    )
    assert upd_loc.status_code == 200
    assert upd_loc.json()["name"] == "Shelf A-Updated"
    assert upd_loc.json()["breadcrumb"] == "Cabinet 1 › Shelf A-Updated"

    # 3. Store item in Shelf A-Updated -> deleting without force MUST be blocked (409 / safety check)
    created_item = (
        await client.post(
            "/api/items",
            json={
                "name": "SN74HC00N",
                "category_path": ["Electronics", "Integrated Circuits"],
                "unit": "pcs",
                "min_quantity": 5,
                "storage_location_id": shelf["id"],
                "initial_quantity": 12,
                "attributes": {"mpn": "SN74HC00N", "package": "DIP-14", "component_class": "ic"},
            },
        )
    ).json()
    item_id = created_item["id"]

    blocked_api = await client.delete(f"/api/locations/{shelf['id']}")
    assert blocked_api.status_code == 409
    assert blocked_api.json()["detail"]["stock_count"] == 1

    blocked_form = await client.post(
        f"/locations/{shelf['id']}/delete",
        data={"confirm_remove_stock": ""},
        follow_redirects=False,
    )
    assert blocked_form.status_code == 303
    assert "delete_blocked=1" in blocked_form.headers["location"]

    # Confirming stock removal deletes Shelf A-Updated and reparents Bin 01 under Cabinet 1
    forced_form = await client.post(
        f"/locations/{shelf['id']}/delete",
        data={"confirm_remove_stock": "true"},
        follow_redirects=False,
    )
    assert forced_form.status_code == 303
    assert forced_form.headers["location"] == "/locations?deleted=1"

    locs_after = (await client.get("/api/locations")).json()
    bin01_after = next(x for x in locs_after if x["id"] == sub_bin["id"])
    assert bin01_after["parent_id"] == cab["id"]

    # 4. Quick-View Drawer links Edit Item to full view (/items/{id}?edit=1), where central edit form updates item
    drawer_view = await client.get(f"/items/{item_id}/drawer")
    assert drawer_view.status_code == 200
    assert f'href="/items/{item_id}?edit=1"' in drawer_view.text
    assert f'action="/items/{item_id}/update"' not in drawer_view.text

    full_edit = await client.get(f"/items/{item_id}?edit=1")
    assert full_edit.status_code == 200
    assert f'action="/items/{item_id}/update"' in full_edit.text
    assert "isEditing: true" in full_edit.text

    upd_drawer = await client.post(
        f"/items/{item_id}/update",
        data={
            "name": "SN74HC00N Quad NAND",
            "description": "Updated description",
            "category_path_str": "Electronics > Integrated Circuits",
            "unit": "pcs",
            "min_quantity": "20",
            "attr_mpn": "SN74HC00N",
            "attr_package": "DIP-14",
            "attr_manufacturer": "Texas Instruments",
            "attr_voltage": "2V - 6V",
        },
        headers={"HX-Request": "true"},
    )
    assert upd_drawer.status_code == 200
    assert "SN74HC00N Quad NAND" in upd_drawer.text
    assert "Texas Instruments" in upd_drawer.text
    assert upd_drawer.headers.get("HX-Trigger") == "beakerItemUpdated"

    # 5. Verify RBAC protection when AUTH_MODE=local (unauthenticated guest lacks location:manage / item:update)
    monkeypatch.setenv("AUTH_MODE", "local")
    get_settings.cache_clear()
    guest_item_upd = await client.put(f"/api/items/{item_id}", json={"name": "Forbidden Edit"})
    assert guest_item_upd.status_code == 403
    guest_loc_del = await client.delete(f"/api/locations/{cab['id']}")
    assert guest_loc_del.status_code == 403
    monkeypatch.setenv("AUTH_MODE", "disabled")
    get_settings.cache_clear()


async def test_issue10_cancellable_background_ai_job_ui_lock_and_token_telemetry(
    client: AsyncClient,
) -> None:
    gate = asyncio.Event()
    started = asyncio.Event()

    async def _slow_llm(*_args, **_kwargs):
        started.set()
        await gate.wait()
        _provider_token_usage.set(
            TokenUsageMetrics(prompt_tokens=320, completion_tokens=110, total_tokens=430)
        )
        return {
            "components": [
                {
                    "component_class": "resistor",
                    "suggested_name": "4.7kΩ 0805 Resistor",
                    "description": "Thick film SMD resistor",
                    "category_path": ["Electronics", "Resistors"],
                    "quantity": 10,
                    "ymin": 0.2,
                    "xmin": 0.2,
                    "ymax": 0.5,
                    "xmax": 0.5,
                    "value": "4.7kΩ",
                    "package": "0805",
                    "confidence": 0.95,
                }
            ]
        }

    # 1. Start a slow job -> verify progress bar, UI lock, view-navigation persistence, and cancellation
    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_slow_llm):
        start_htmx = await client.post(
            "/items/capture/jobs",
            data={"prompt_text": "10x 4.7k 0805", "storage_location_id": ""},
            headers={"HX-Request": "true"},
        )
        assert start_htmx.status_code == 200
        assert '<progress' in start_htmx.text
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Navigate away to /inventory -> global running AI job banner is displayed
        inv_while_running = await client.get("/inventory")
        assert inv_while_running.status_code == 200
        assert "ai-job-global-bar" in inv_while_running.text

        # Navigate back to /items/capture (without job_id query!) -> clean progress card restored without locked input card!
        cap_while_running = await client.get("/items/capture")
        assert cap_while_running.status_code == 200
        assert 'id="ai-job-progress-bar"' in cap_while_running.text
        assert "/cancel" in cap_while_running.text
        assert 'class="capture-step1-card"' not in cap_while_running.text
        assert 'id="capture-analyze-form"' not in cap_while_running.text

        running_job = AiJobService.get_running_job_for_user(1)
        assert running_job is not None
        cancel_resp = await client.post(
            f"/items/capture/jobs/{running_job.job_id}/cancel",
            headers={"HX-Request": "true", "HX-Target": "capture-review-stage"},
        )
        assert cancel_resp.status_code == 200
        assert "cancelled" in cancel_resp.text.lower()
        assert AiJobService.get_running_job_for_user(1) is None

    # Cancelled run must NOT have written an AiUsageLog entry
    async with get_session_factory()() as session:
        logs_after_cancel = (await session.execute(select(AiUsageLog))).scalars().all()
        assert len(logs_after_cancel) == 0

    # 2. Run a job to completion -> verify AiUsageLog row & /admin telemetry display
    gate.set()
    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_slow_llm):
        job_api = await client.post("/api/ai/jobs", data={"prompt_text": "10x 4.7k 0805"})
        assert job_api.status_code == 202
        completed_job_id = job_api.json()["job_id"]
        job_obj = AiJobService.get_job(completed_job_id)
        assert job_obj is not None and job_obj.task is not None
        await job_obj.task

    polled = await client.get(f"/items/capture/jobs/{completed_job_id}/poll")
    assert polled.status_code == 200
    assert "4.7kΩ 0805 Resistor" in polled.text
    assert "430 tok" in polled.text

    usage_api = await client.get("/api/admin/ai-usage")
    assert usage_api.status_code == 200
    u_json = usage_api.json()
    assert u_json["total_runs"] == 1
    assert u_json["prompt_tokens"] == 320
    assert u_json["completion_tokens"] == 110
    assert u_json["total_tokens"] == 430

    admin_html = (await client.get("/admin")).text
    assert "AiUsageLog" in admin_html
    assert "430" in admin_html


async def test_issue11_sticky_review_bar_quick_deselect_and_board_level_prompt(
    client: AsyncClient,
) -> None:
    # Verify board-level capture rule in system prompt
    built_prompt = LLMService._build_system_prompt("en", [["Electronics", "Microcontrollers"]])
    assert "Board-Level Capture Rule" in built_prompt
    assert "NEVER decompose an assembled development board" in built_prompt

    multi_payload = {
        "components": [
            {
                "component_class": "ic",
                "suggested_name": "NE555P Timer",
                "description": "Precision timer",
                "category_path": ["Electronics", "Integrated Circuits"],
                "quantity": 1,
                "ymin": 0.1,
                "xmin": 0.1,
                "ymax": 0.4,
                "xmax": 0.4,
                "mpn": "NE555P",
                "package": "DIP-8",
                "confidence": 0.94,
            },
            {
                "component_class": "resistor",
                "suggested_name": "10kΩ 0805 Resistor",
                "description": "SMD resistor",
                "category_path": ["Electronics", "Resistors"],
                "quantity": 1,
                "ymin": 0.5,
                "xmin": 0.5,
                "ymax": 0.7,
                "xmax": 0.7,
                "value": "10kΩ",
                "package": "0805",
                "confidence": 0.91,
            },
        ]
    }
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        return_value=multi_payload,
    ):
        rev = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "NE555P and 10k 0805"},
            headers={"HX-Request": "true"},
        )
    assert rev.status_code == 200
    assert "review-sticky-bar" in rev.text
    assert "batch-quick-deselect-btn" in rev.text
    assert "toggleBatchItem(0)" in rev.text
    assert "toggleBatchItem(1)" in rev.text

    # Deselect item #1 (include__1="") and save batch -> only NE555P is created
    save_batch = await client.post(
        "/items/create-batch",
        data={
            "item_count": "2",
            "include__0": "true",
            "name__0": "NE555P Timer",
            "category_path_str__0": "Electronics > Integrated Circuits",
            "initial_quantity__0": "3",
            "min_quantity__0": "1",
            "unit__0": "pcs",
            "attr_mpn__0": "NE555P",
            "attr_component_class__0": "ic",
            "include__1": "",
            "name__1": "10kΩ 0805 Resistor",
        },
        follow_redirects=False,
    )
    assert save_batch.status_code == 303
    all_items = (await client.get("/api/items")).json()
    assert len(all_items) == 1
    assert all_items[0]["name"] == "NE555P Timer"


async def test_issue12_strict_class_segregated_inventory_and_omni_search_syntax(
    client: AsyncClient,
) -> None:
    bin_a = (await client.post("/api/locations", json={"name": "Rack Bin A"})).json()
    bin_b = (await client.post("/api/locations", json={"name": "Spool Shelf B"})).json()

    await client.post(
        "/api/items",
        json={
            "name": "CD4011BE CMOS NAND",
            "plugin_type": "electronics",
            "category_path": ["Electronics", "Integrated Circuits"],
            "storage_location_id": bin_a["id"],
            "initial_quantity": 8,
            "attributes": {"mpn": "CD4011BE", "package": "DIP-14", "component_class": "ic"},
        },
    )
    await client.post(
        "/api/items",
        json={
            "name": "4.7kΩ 1% Resistor",
            "plugin_type": "electronics",
            "category_path": ["Electronics", "Resistors"],
            "storage_location_id": bin_a["id"],
            "initial_quantity": 50,
            "attributes": {"value": "4.7kΩ", "package": "0805", "component_class": "resistor"},
        },
    )
    await client.post(
        "/api/items",
        json={
            "name": "Prusament PETG Jet Black",
            "plugin_type": "filament",
            "category_path": ["Filaments", "PETG"],
            "unit": "g",
            "storage_location_id": bin_b["id"],
            "initial_quantity": 850,
            "attributes": {"material": "PETG", "color_name": "Jet Black"},
        },
    )

    # 1. /inventory (even if ?domain=all is passed) strictly renders Electronics only — never mixed!
    inv_default = await client.get("/inventory?domain=all")
    assert inv_default.status_code == 200
    assert "CD4011BE CMOS NAND" in inv_default.text
    assert "4.7kΩ 1% Resistor" in inv_default.text
    assert "Prusament PETG Jet Black" not in inv_default.text
    assert "All Modules" not in inv_default.text

    # 2. /inventory?domain=filament strictly renders Filament items only!
    inv_filament = await client.get("/inventory?domain=filament")
    assert inv_filament.status_code == 200
    assert "Prusament PETG Jet Black" in inv_filament.text
    assert "CD4011BE CMOS NAND" not in inv_filament.text

    # 3. Omni-Search quick pills + inline query syntax: class:ic, type:filament, loc:<id>
    assert 'applyOmniToken(\'class:ic\')' in inv_default.text

    omni_ic = await client.get("/omni-search?q=class:ic")
    assert omni_ic.status_code == 200
    assert "CD4011BE CMOS NAND" in omni_ic.text
    assert "4.7kΩ 1% Resistor" not in omni_ic.text
    assert "Prusament PETG Jet Black" not in omni_ic.text

    omni_fil = await client.get("/omni-search?q=type:filament")
    assert omni_fil.status_code == 200
    assert "Prusament PETG Jet Black" in omni_fil.text
    assert "CD4011BE CMOS NAND" not in omni_fil.text

    omni_loc = await client.get(f"/omni-search?q=loc:{bin_b['id']}")
    assert omni_loc.status_code == 200
    assert "Spool Shelf B" in omni_loc.text
    assert "Prusament PETG Jet Black" in omni_loc.text
    assert "CD4011BE CMOS NAND" not in omni_loc.text
