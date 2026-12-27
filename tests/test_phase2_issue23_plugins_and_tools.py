from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, ItemStock, Role, StorageLocation, User
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    CurrentUserContext,
    ESeriesStockService,
    ToolLoaderService,
    ToolPermissionError,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase2_tools.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_i18n_service().reload()


def test_eseries_engineering_value_parser_and_rounding() -> None:
    es = ESeriesStockService
    assert es.parse_engineering_value("4.7k", kind="resistance") == pytest.approx(4700.0)
    assert es.parse_engineering_value("4k7", kind="resistance") == pytest.approx(4700.0)
    assert es.parse_engineering_value("4,7 kΩ ±1% 1/4W", kind="resistance") == pytest.approx(4700.0)
    assert es.parse_engineering_value("470R", kind="resistance") == pytest.approx(470.0)
    assert es.parse_engineering_value("2R2", kind="resistance") == pytest.approx(2.2)
    assert es.parse_engineering_value("1.5M", kind="resistance") == pytest.approx(1.5e6)

    # Must ignore SMD package code 0805 / voltage 50V when extracting capacitance
    assert es.parse_engineering_value("100nF 50V X7R 0805", kind="capacitance") == pytest.approx(100e-9)
    assert es.parse_engineering_value("0.1 µF", kind="capacitance") == pytest.approx(100e-9)
    assert es.parse_engineering_value("2u2", kind="capacitance") == pytest.approx(2.2e-6)
    assert es.parse_engineering_value("22 pF", kind="capacitance") == pytest.approx(22e-12)
    assert es.parse_engineering_value("15.9 kHz", kind="frequency") == pytest.approx(15900.0)

    assert es.nearest_eseries(205.0, "E24", direction="up") == pytest.approx(220.0)
    assert es.nearest_eseries(205.0, "E24", direction="down") == pytest.approx(200.0)


def test_electronics_plugin_manifest_and_bilingual_locales() -> None:
    plugin_srv = get_plugin_loader_service()
    plugin_srv.reload_plugins()
    elec = plugin_srv.get_plugin("electronics")
    assert elec is not None
    assert elec.icon == "cpu"
    assert elec.default_unit == "pcs"
    attr_keys = {a.key for a in elec.attributes}
    assert {"value", "package", "footprint", "mpn", "manufacturer", "voltage", "datasheet_url"}.issubset(
        attr_keys
    )
    assert plugin_srv.load_prompt_template("electronics") is not None

    i18n = get_i18n_service()
    i18n.reload()
    assert i18n.translate("plugins.electronics.display_name", locale="en") == "Electronics"
    assert i18n.translate("plugins.electronics.display_name", locale="de") == "Elektronik"
    assert i18n.translate("tools.voltage_divider.name", locale="de") == "Spannungsteiler"
    assert i18n.translate("tools.led_series_resistor.name", locale="de") == "LED-Vorwiderstand"


@pytest.mark.asyncio
async def test_stock_aware_calculators_match_inventory_bins(client: AsyncClient) -> None:
    # Seed workshop bins and real passive inventory (Resistors + Capacitor)
    session_factory = get_session_factory()
    async with session_factory() as session:
        res_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.passives.resistors")
            )
        ).scalar_one()
        cap_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.passives.capacitors")
            )
        ).scalar_one()

        bin_r = StorageLocation(name="Drawer R-01", code="BKR:LOC:R01")
        bin_c = StorageLocation(name="Drawer C-01", code="BKR:LOC:C01")
        session.add_all([bin_r, bin_c])
        await session.flush()

        r10k = Item(
            plugin_type="electronics",
            code="ITM-R10K",
            name="10k SMD Resistor 0805",
            category_id=res_cat.id,
            unit="pcs",
            attributes={"value": "10 kΩ ±1%", "package": "0805", "component_class": "resistor"},
        )
        r20k = Item(
            plugin_type="electronics",
            code="ITM-R20K",
            name="20k SMD Resistor 0805",
            category_id=res_cat.id,
            unit="pcs",
            attributes={"value": "20k", "package": "0805", "component_class": "resistor"},
        )
        r220 = Item(
            plugin_type="electronics",
            code="ITM-R220",
            name="220 Ohm THT Resistor",
            category_id=res_cat.id,
            unit="pcs",
            attributes={"value": "220 Ω 1/4W", "package": "Axial", "component_class": "resistor"},
        )
        c100n = Item(
            plugin_type="electronics",
            code="ITM-C100N",
            name="100nF MLCC 0805",
            category_id=cap_cat.id,
            unit="pcs",
            attributes={"value": "100nF 50V X7R 0805", "package": "0805", "component_class": "capacitor"},
        )
        session.add_all([r10k, r20k, r220, c100n])
        await session.flush()

        session.add_all(
            [
                ItemStock(item_id=r10k.id, storage_location_id=bin_r.id, quantity=50),
                ItemStock(item_id=r20k.id, storage_location_id=bin_r.id, quantity=30),
                ItemStock(item_id=r220.id, storage_location_id=bin_r.id, quantity=40),
                ItemStock(item_id=c100n.id, storage_location_id=bin_c.id, quantity=120),
            ]
        )
        await session.commit()

    # 1. Voltage Divider: 5V -> 3.3V with in_stock_only=True must find 10k / 20k pair (3.3333V)
    vd_resp = await client.post(
        "/api/tools/electronics/voltage_divider/execute",
        json={
            "v_in": "5V",
            "v_out": "3.3V",
            "r_min": "1k",
            "r_max": "100k",
            "series": "E24",
            "in_stock_only": True,
        },
    )
    assert vd_resp.status_code == 200
    vd_data = vd_resp.json()["result"]
    assert vd_data["stocked_resistors_scanned"] == 3
    assert len(vd_data["pairs"]) >= 1
    top_pair = vd_data["pairs"][0]
    assert top_pair["r1_label"] == "10 kΩ"
    assert top_pair["r2_label"] == "20 kΩ"
    assert top_pair["stock_count"] == 2
    assert top_pair["r1_stock"]["location_name"] == "Drawer R-01"
    assert top_pair["r2_stock"]["total_quantity"] == 30

    # Validation error when Vout >= Vin
    vd_bad = await client.post(
        "/api/tools/electronics/voltage_divider/execute",
        json={"v_in": "3.3V", "v_out": "5V"},
    )
    assert vd_bad.status_code == 400

    # 2. LED Series Resistor: 5V supply, 1.9V Red LED, 15mA -> exact 206.67 Ω, safe E24 220 Ω in stock!
    led_resp = await client.post(
        "/api/tools/electronics/led_series_resistor/execute",
        json={
            "v_supply": "5V",
            "v_forward": "1.9V",
            "i_forward_ma": "15mA",
            "led_count": 1,
            "series": "E24",
        },
    )
    assert led_resp.status_code == 200
    led_res = led_resp.json()["result"]
    assert led_res["r_exact_ohms"] == pytest.approx(206.67, abs=0.02)
    assert led_res["r_safe_label"] == "220 Ω"
    assert led_res["safe_standard_stock"] is not None
    assert led_res["safe_standard_stock"]["code"] == "ITM-R220"
    assert any(
        alt["item"]["code"] == "ITM-R220" and alt["is_safe_current"] is True
        for alt in led_res["stocked_alternatives"]
    )

    # 3. RC Filter: both find_rc (159 Hz -> 10k + 100nF) and analyze_rc (10k + 100n -> ~159.15 Hz)
    rc_find = await client.post(
        "/api/tools/electronics/rc_filter/execute",
        json={
            "calc_mode": "find_rc",
            "cutoff_hz": "159Hz",
            "r_min": "1k",
            "r_max": "100k",
            "in_stock_only": True,
        },
    )
    assert rc_find.status_code == 200
    rc_pairs = rc_find.json()["result"]["pairs"]
    assert len(rc_pairs) >= 1
    assert rc_pairs[0]["r_label"] == "10 kΩ"
    assert rc_pairs[0]["c_label"] == "100 nF"
    assert rc_pairs[0]["stock_count"] == 2
    assert rc_pairs[0]["c_stock"]["location_name"] == "Drawer C-01"

    rc_analyze = await client.post(
        "/api/tools/electronics/rc_filter/execute",
        json={"calc_mode": "analyze_rc", "resistance": "10k", "capacitance": "100n"},
    )
    assert rc_analyze.status_code == 200
    rc_a = rc_analyze.json()["result"]
    assert rc_a["cutoff_hz"] == pytest.approx(159.1549, rel=1e-3)
    assert rc_a["tau_label"] == "1 ms"
    assert rc_a["r_stock"]["code"] == "ITM-R10K"
    assert rc_a["c_stock"]["code"] == "ITM-C100N"


@pytest.mark.asyncio
async def test_custom_user_tools_reload_rbac_and_contextual_drawer(client: AsyncClient) -> None:
    settings = get_settings()

    # 1. Drop a custom Tier-1 CSV table tool AND a custom Tier-3 Python tool into DATA_DIR/custom_tools
    tap_dir = settings.custom_tools_dir / "metric_tap_chart"
    tap_dir.mkdir(parents=True, exist_ok=True)
    (tap_dir / "tool.yaml").write_text(
        "id: metric_tap_chart\n"
        "name: Metric Tap Drill Chart\n"
        "domain: general\n"
        "icon: ruler\n"
        "mode: table\n"
        "permissions: [item:read]\n",
        encoding="utf-8",
    )
    (tap_dir / "table.csv").write_text(
        "Thread,Pitch,Tap Drill\nM3,0.5 mm,2.5 mm\nM4,0.7 mm,3.3 mm\n",
        encoding="utf-8",
    )

    admin_tool_dir = settings.custom_tools_dir / "restricted_diag"
    (admin_tool_dir / "locales").mkdir(parents=True, exist_ok=True)
    (admin_tool_dir / "tool.yaml").write_text(
        "id: restricted_diag\n"
        "name: Admin Diagnostics\n"
        "domain: general\n"
        "icon: lock\n"
        "mode: python\n"
        "permissions: [system:admin]\n",
        encoding="utf-8",
    )
    (admin_tool_dir / "widget.html").write_text("<div>Admin Custom Tool</div>", encoding="utf-8")
    (admin_tool_dir / "handler.py").write_text(
        "async def execute(payload, ctx):\n"
        "    return {'echo': payload.get('ping', 'pong'), 'user': ctx.user.username}\n",
        encoding="utf-8",
    )
    (admin_tool_dir / "locales" / "de.json").write_text(
        json.dumps({"tools": {"restricted_diag": {"name": "Admin-Diagnose"}}}),
        encoding="utf-8",
    )

    # Trigger live reload via /api/admin/tools/reload
    reload_resp = await client.post("/api/admin/tools/reload")
    assert reload_resp.status_code == 200
    reload_json = reload_resp.json()
    assert reload_json["ok"] is True
    assert "general/metric_tap_chart" in reload_json["tools"]
    assert "general/restricted_diag" in reload_json["tools"]

    # Execute custom Python tool
    exec_resp = await client.post(
        "/api/tools/general/restricted_diag/execute",
        json={"ping": "beaker"},
    )
    assert exec_resp.status_code == 200
    assert exec_resp.json()["result"]["echo"] == "beaker"

    # Verify custom tool DE locale merged into I18nService
    assert get_i18n_service().translate("tools.restricted_diag.name", locale="de") == "Admin-Diagnose"

    # Verify RBAC gate blocks guest role from executing a system:admin tool
    guest_role = Role(id=99, name="guest", description="Guest", permissions=["item:read"])
    guest_user = User(id=99, username="kiosk_guest", display_name="Guest", role_id=99)
    guest_ctx = CurrentUserContext(user=guest_user, role=guest_role)
    session_factory = get_session_factory()
    async with session_factory() as session:
        with pytest.raises(ToolPermissionError):
            await get_tool_loader_service().execute_tool(
                "general",
                "restricted_diag",
                {},
                session=session,
                user=guest_ctx,
            )

    # 2. Verify Workbench Tools Drawer renders built-in + custom table tools and keeps resistorCalculator
    dash_resp = await client.get("/")
    assert dash_resp.status_code == 200
    dash_html = dash_resp.text
    assert 'id="workbench-tools-drawer"' in dash_html
    assert 'x-data="resistorCalculator"' in dash_html
    assert "Metric Tap Drill Chart" in dash_html
    assert "2.5 mm" in dash_html
    assert 'id="wb-tab-pcb_inspector"' in dash_html
    assert 'data-wb-mobile="false"' in dash_html
    assert "wb-desktop-only" in dash_html

    # 3. Verify Contextual Tools in Item Detail Drawer for a Resistor vs Microcontroller
    async with session_factory() as session:
        res_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.passives.resistors")
            )
        ).scalar_one()
        mcu_cat = (
            await session.execute(
                select(Category).where(Category.slug == "electronics.microcontrollers")
            )
        ).scalar_one()
        res_item = Item(
            plugin_type="electronics",
            code="ITM-CTX-RES",
            name="4.7k Pullup Resistor",
            category_id=res_cat.id,
            attributes={"value": "4.7k"},
        )
        mcu_item = Item(
            plugin_type="electronics",
            code="ITM-CTX-MCU",
            name="ESP32-S3 Module",
            category_id=mcu_cat.id,
            attributes={"mpn": "ESP32-S3-WROOM-1"},
        )
        session.add_all([res_item, mcu_item])
        await session.commit()
        res_id, mcu_id = res_item.id, mcu_item.id

    res_drawer = await client.get(f"/items/{res_id}/drawer")
    assert res_drawer.status_code == 200
    assert "openToolsDrawer(&#39;voltage_divider&#39;)" in res_drawer.text or "openToolsDrawer('voltage_divider')" in res_drawer.text
    assert "openToolsDrawer(&#39;led_series_resistor&#39;)" in res_drawer.text or "openToolsDrawer('led_series_resistor')" in res_drawer.text
    assert "openToolsDrawer(&#39;rc_filter&#39;)" in res_drawer.text or "openToolsDrawer('rc_filter')" in res_drawer.text

    mcu_drawer = await client.get(f"/items/{mcu_id}/drawer")
    assert mcu_drawer.status_code == 200
    assert "voltage_divider" not in mcu_drawer.text
