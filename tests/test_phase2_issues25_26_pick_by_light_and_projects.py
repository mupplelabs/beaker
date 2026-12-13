"""Phase 2 — Issue #25 (ESP32 Pick-by-Light) & Issue #26 (Projects & BOM management)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Item,
    ItemStock,
    Project,
    ProjectBomItem,
    ProjectStatus,
    RestockStatus,
    Role,
    StockTransaction,
    StorageLocation,
    TransactionReason,
)
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    HardwareError,
    InventoryService,
    LocationHardwareService,
    ProjectService,
    get_plugin_loader_service,
)
from app.services.hardware_service import (
    EffectiveHardwareConfig,
    normalize_color,
    normalize_host,
    parse_led_indices,
)


# --------------------------------------------------------------------------- fixtures


@pytest.fixture()
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'beaker_phase2_25_26.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)

    calls: dict[str, list] = {"http": [], "mqtt": []}

    async def fake_http(url: str) -> None:
        calls["http"].append(url)
        if "unreachable" in url:
            raise HardwareError("connection refused")

    async def fake_mqtt(host: str, port: int, topic: str, payload: str) -> None:
        calls["mqtt"].append((host, port, topic, json.loads(payload)))

    monkeypatch.setattr(LocationHardwareService, "_send_http", staticmethod(fake_http))
    monkeypatch.setattr(LocationHardwareService, "_send_mqtt", staticmethod(fake_mqtt))

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        yield {"client": client, "factory": factory, "calls": calls}

    LocationHardwareService.cancel_all_auto_off()
    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()


async def _admin_id(session) -> int:
    from app.models import User

    user = (await session.execute(select(User).order_by(User.id))).scalars().first()
    assert user is not None and user.id is not None
    return user.id


async def _make_item(session, name: str, *, qty: float = 0.0, loc: StorageLocation | None = None, min_qty: float = 0.0):
    item = Item(name=name, code=f"ITM-{name.upper().replace(' ', '')}", min_quantity=min_qty)
    session.add(item)
    await session.commit()
    await session.refresh(item)
    if loc is not None and qty > 0:
        uid = await _admin_id(session)
        await InventoryService.adjust_stock(
            session,
            item_id=item.id,
            storage_location_id=loc.id,
            user_id=uid,
            delta=qty,
            reason=TransactionReason.INVENTORY,
        )
    return item


async def _make_loc(session, name: str, hw: dict | None = None) -> StorageLocation:
    loc = StorageLocation(name=name, hardware_config=hw)
    session.add(loc)
    await session.commit()
    await session.refresh(loc)
    return loc


# ------------------------------------------------------------ #25 service unit tests


def test_hardware_helpers_normalize_input():
    assert normalize_host("http://shelf-a.local/") == "shelf-a.local"
    assert normalize_host("192.168.1.50:8080/path") == "192.168.1.50:8080"
    assert normalize_host("bad host!") == ""
    assert normalize_color("FF0000") == "#ff0000"
    assert normalize_color("nope", "#123456") == "#123456"
    assert parse_led_indices("6, 7;7 x 9") == [6, 7, 9]
    assert LocationHardwareService.build_location_config(host="", box="", leds="") is None
    assert LocationHardwareService.build_location_config(box="14", leds="6,7", color="#00FF00") == {
        "box": 14,
        "leds": [6, 7],
        "color": "#00ff00",
    }


def test_resolve_target_and_http_url():
    cfg = EffectiveHardwareConfig(default_host="10.0.0.5", default_color="#00e5ff")
    loc = StorageLocation(id=3, name="Bin 3", hardware_config={"box": 14})
    target = LocationHardwareService.resolve_target(loc, cfg)
    assert target is not None and target.host == "10.0.0.5" and target.box == 14
    assert LocationHardwareService.build_http_url(target) == "http://10.0.0.5/?b=14&c=00e5ff"
    assert LocationHardwareService.build_http_url(target, on=False) == "http://10.0.0.5/?b=0"

    led_loc = StorageLocation(id=4, name="Bin 4", hardware_config={"host": "esp.local", "leds": [6, 7], "color": "#ff0000"})
    led_target = LocationHardwareService.resolve_target(led_loc, cfg)
    assert LocationHardwareService.build_http_url(led_target) == "http://esp.local/?leds=6,7&c=ff0000"

    # Unmapped bins and missing controller host resolve to None
    assert LocationHardwareService.resolve_target(StorageLocation(id=5, name="x"), cfg) is None
    no_host_cfg = EffectiveHardwareConfig(default_host="")
    assert LocationHardwareService.resolve_target(loc, no_host_cfg) is None


async def test_illuminate_and_turn_off_via_http(env):
    calls = env["calls"]
    async with env["factory"]() as session:
        await LocationHardwareService.save_config(
            session,
            transport="http",
            default_host="10.0.0.5",
            mqtt_host="",
            mqtt_port=1883,
            mqtt_topic="",
            default_color="#00e5ff",
            auto_off_seconds=0,
            user_id=None,
        )
        loc = await _make_loc(session, "Bin A", {"box": 7})
        res = await LocationHardwareService.illuminate_location(session, loc.id)
        assert res.ok and res.action == "on" and res.transport == "http"
        assert calls["http"] == ["http://10.0.0.5/?b=7&c=00e5ff"]

        off = await LocationHardwareService.turn_off_location(session, loc.id)
        assert off.ok and calls["http"][-1] == "http://10.0.0.5/?b=0"

        unmapped = await _make_loc(session, "Bin B")
        res_unmapped = await LocationHardwareService.illuminate_location(session, unmapped.id)
        assert not res_unmapped.ok and res_unmapped.message == "not_configured"

        broken = await _make_loc(session, "Bin C", {"box": 2, "host": "unreachable.local"})
        res_broken = await LocationHardwareService.illuminate_location(session, broken.id)
        assert not res_broken.ok and "connection refused" in res_broken.message


async def test_illuminate_via_mqtt_and_turn_off_all(env):
    calls = env["calls"]
    async with env["factory"]() as session:
        await LocationHardwareService.save_config(
            session,
            transport="mqtt",
            default_host="10.0.0.5",
            mqtt_host="broker.local",
            mqtt_port=1884,
            mqtt_topic="beaker/shelves",
            default_color="#ff00ff",
            auto_off_seconds=0,
            user_id=None,
        )
        loc = await _make_loc(session, "MQTT Bin", {"box": 3, "leds": [1, 2]})
        http_loc = await _make_loc(session, "HTTP Bin", {"box": 4, "transport": "http", "host": "esp-b.local"})
        res = await LocationHardwareService.illuminate_location(session, loc.id)
        assert res.ok and res.transport == "mqtt"
        host, port, topic, payload = calls["mqtt"][0]
        assert (host, port, topic) == ("broker.local", 1884, "beaker/shelves")
        assert payload == {"state": "on", "b": 3, "leds": [1, 2], "color": "#ff00ff", "location_id": loc.id}

        results = await LocationHardwareService.turn_off_all(session)
        assert results and all(r.ok and r.action == "off" for r in results)
        assert "http://10.0.0.5/?b=0" in calls["http"]
        assert "http://esp-b.local/?b=0" in calls["http"]
        assert any(p == {"state": "off", "b": 0} for *_rest, p in calls["mqtt"])
        assert http_loc.id is not None


async def test_auto_off_is_scheduled_after_timeout(env, monkeypatch):
    calls = env["calls"]
    async with env["factory"]() as session:
        await LocationHardwareService.save_config(
            session,
            transport="http",
            default_host="10.0.0.9",
            mqtt_host="",
            mqtt_port=1883,
            mqtt_topic="",
            default_color="#00e5ff",
            auto_off_seconds=1,
            user_id=None,
        )
        loc = await _make_loc(session, "Auto Bin", {"box": 5})
        real_sleep = asyncio.sleep
        monkeypatch.setattr("app.services.hardware_service.asyncio.sleep", lambda _s: real_sleep(0))
        res = await LocationHardwareService.illuminate_location(session, loc.id)
        assert res.ok
        for _ in range(10):
            await real_sleep(0)
            if "http://10.0.0.9/?b=0" in calls["http"]:
                break
        assert calls["http"] == ["http://10.0.0.9/?b=5&c=00e5ff", "http://10.0.0.9/?b=0"]
        assert LocationHardwareService.pending_auto_off_count() == 0


# --------------------------------------------------------------- #25 routes & RBAC


async def test_illuminate_route_returns_htmx_feedback_and_trigger(env):
    client: AsyncClient = env["client"]
    async with env["factory"]() as session:
        await LocationHardwareService.save_config(
            session, transport="http", default_host="10.0.0.5", mqtt_host="", mqtt_port=1883,
            mqtt_topic="", default_color="#00e5ff", auto_off_seconds=0, user_id=None,
        )
        loc = await _make_loc(session, "Route Bin", {"box": 11})
        item = await _make_item(session, "LED Red", qty=5, loc=loc)

    resp = await client.post(f"/hardware/locations/{loc.id}/illuminate", headers={"HX-Request": "true"})
    assert resp.status_code == 200
    assert "1 bin(s) lit" in resp.text
    assert json.loads(resp.headers["HX-Trigger"]) == {"beakerBinLit": {"locationIds": [loc.id]}}

    off = await client.post(f"/hardware/locations/{loc.id}/off")
    assert off.status_code == 200 and off.json()["ok"] is True
    assert env["calls"]["http"][-1] == "http://10.0.0.5/?b=0"

    # Drawer & location detail render the live "Illuminate Bin" trigger
    drawer = await client.get(f"/items/{item.id}/drawer")
    assert f'hx-post="/hardware/locations/{loc.id}/illuminate"' in drawer.text
    pane = await client.get(f"/locations/{loc.id}")
    assert f'hx-post="/hardware/locations/{loc.id}/illuminate"' in pane.text
    assert "Pick-by-Light LED Mapping" in pane.text

    missing = await client.post("/hardware/locations/99999/illuminate")
    assert missing.status_code == 404


async def test_location_hardware_mapping_form(env):
    client: AsyncClient = env["client"]
    async with env["factory"]() as session:
        loc = await _make_loc(session, "Mapping Bin")
    resp = await client.post(
        f"/locations/{loc.id}/hardware",
        data={"host": "http://shelf-b.local/", "box": "14", "leds": "6, 7", "color": "#00FF00"},
        follow_redirects=False,
    )
    assert resp.status_code == 303 and resp.headers["location"].endswith("saved=hardware")
    async with env["factory"]() as session:
        refreshed = await session.get(StorageLocation, loc.id)
        assert refreshed.hardware_config == {"host": "shelf-b.local", "box": 14, "leds": [6, 7], "color": "#00ff00"}

    cleared = await client.post(f"/locations/{loc.id}/hardware", data={"box": "", "leds": ""}, follow_redirects=False)
    assert cleared.status_code == 303
    async with env["factory"]() as session:
        assert (await session.get(StorageLocation, loc.id)).hardware_config is None


async def test_admin_hardware_tab_settings_and_test_actions(env):
    client: AsyncClient = env["client"]
    page = await client.get("/admin?tab=hardware")
    assert page.status_code == 200
    assert 'id="admin-tab-hardware"' in page.text
    assert "Turn Off All LEDs" in page.text

    saved = await client.post(
        "/admin/settings/hardware",
        data={
            "transport": "http",
            "default_host": "http://192.168.1.77/",
            "mqtt_host": "",
            "mqtt_port": "1883",
            "mqtt_topic": "",
            "default_color": "#ABCDEF",
            "auto_off_seconds": "45",
        },
        headers={"HX-Request": "true"},
    )
    assert saved.status_code == 200
    assert "Pick-by-Light settings saved." in saved.text
    async with env["factory"]() as session:
        cfg = await LocationHardwareService.get_effective_config(session)
    assert cfg.default_host == "192.168.1.77"
    assert cfg.default_color == "#abcdef"
    assert cfg.auto_off_seconds == 45

    test_resp = await client.post("/admin/hardware/test", data={"action": "test"}, headers={"HX-Request": "true"})
    assert test_resp.status_code == 200 and "1 bin(s) lit" in test_resp.text
    assert env["calls"]["http"][-1] == "http://192.168.1.77/?b=1&c=abcdef"

    off_resp = await client.post("/admin/hardware/test", data={"action": "off_all"})
    assert off_resp.status_code == 200
    assert off_resp.json()["results"][0]["ok"] is True
    assert env["calls"]["http"][-1] == "http://192.168.1.77/?b=0"


async def test_hardware_permissions_are_enforced(env):
    client: AsyncClient = env["client"]
    async with env["factory"]() as session:
        loc = await _make_loc(session, "RBAC Bin", {"box": 1})
        admin_role = (await session.execute(select(Role).where(Role.name == "admin"))).scalars().one()
        # Downgrade the default admin to a guest-like role (trigger only, no configure)
        admin_role.permissions = ["item:read", "hardware:trigger"]
        await session.commit()

    assert (await client.get("/admin?tab=hardware")).status_code == 403
    assert (await client.post("/admin/settings/hardware", data={"transport": "http"})).status_code == 403
    assert (await client.post("/admin/hardware/test", data={"action": "off_all"})).status_code == 403
    assert (await client.post(f"/locations/{loc.id}/hardware", data={"box": "2"})).status_code == 403
    # Trigger stays allowed for guest-like kiosk users
    assert (await client.post(f"/hardware/locations/{loc.id}/illuminate")).status_code == 200
    # Project mutations require project:use
    assert (await client.post("/projects/create", data={"name": "Nope"})).status_code == 403

    async with env["factory"]() as session:
        role = (await session.execute(select(Role).where(Role.name == "admin"))).scalars().one()
        role.permissions = ["item:read"]
        await session.commit()
    assert (await client.post(f"/hardware/locations/{loc.id}/illuminate")).status_code == 403


# ------------------------------------------------------------- #26 projects & BOM


async def test_project_availability_traffic_light(env):
    async with env["factory"]() as session:
        uid = await _admin_id(session)
        bin_a = await _make_loc(session, "Bin A")
        r10k = await _make_item(session, "R 10k", qty=100, loc=bin_a)
        c100n = await _make_item(session, "C 100n", qty=3, loc=bin_a)
        mcu = await _make_item(session, "ESP32", qty=0)

        project = await ProjectService.create_project(session, name="Weather Station", owner_user_id=uid)
        await ProjectService.add_bom_item(session, project.id, item_id=r10k.id, required_quantity=10, notes="R1, R2")
        await ProjectService.add_bom_item(session, project.id, item_id=c100n.id, required_quantity=5)
        await ProjectService.add_bom_item(session, project.id, item_id=mcu.id, required_quantity=1)
        # Adding the same part again merges quantities and designators
        merged = await ProjectService.add_bom_item(session, project.id, item_id=r10k.id, required_quantity=2, notes="R5")
        assert merged.required_quantity == 12 and merged.notes == "R1, R2, R5"

        avail = await ProjectService.compute_availability(session, project.id)
        status = {ln.item.name: (ln.status, ln.shortage) for ln in avail.lines}
        assert status == {"R 10k": ("ok", 0.0), "C 100n": ("partial", 2.0), "ESP32": ("missing", 1.0)}
        assert avail.overall_status == "missing"
        assert (avail.ok_count, avail.partial_count, avail.missing_count) == (1, 1, 1)
        assert avail.location_ids == [bin_a.id]

        with pytest.raises(ValueError):
            await ProjectService.add_bom_item(session, project.id, item_id=mcu.id, required_quantity=0)


async def test_add_shortages_to_restock_list(env):
    async with env["factory"]() as session:
        uid = await _admin_id(session)
        bin_a = await _make_loc(session, "Bin A")
        ok_item = await _make_item(session, "Plenty", qty=50, loc=bin_a)
        short_item = await _make_item(session, "Scarce", qty=1, loc=bin_a)
        project = await ProjectService.create_project(session, name="Robot", owner_user_id=uid)
        await ProjectService.add_bom_item(session, project.id, item_id=ok_item.id, required_quantity=5)
        await ProjectService.add_bom_item(session, project.id, item_id=short_item.id, required_quantity=4)
        project_id = project.id

    resp = await env["client"].post(f"/projects/{project_id}/restock-shortages", follow_redirects=False)
    assert resp.status_code == 303 and "flagged=1" in resp.headers["location"]

    async with env["factory"]() as session:
        scarce = await session.get(Item, short_item.id)
        plenty = await session.get(Item, ok_item.id)
        assert scarce.restock_status == RestockStatus.NEEDED
        assert "Project 'Robot': short 3" in (scarce.restock_note or "")
        assert plenty.restock_status == RestockStatus.OK

    restock_page = await env["client"].get("/restock")
    assert "Scarce" in restock_page.text


async def test_project_checkout_books_project_checkout_transactions(env):
    calls = env["calls"]
    async with env["factory"]() as session:
        await LocationHardwareService.save_config(
            session, transport="http", default_host="10.0.0.5", mqtt_host="", mqtt_port=1883,
            mqtt_topic="", default_color="#00e5ff", auto_off_seconds=0, user_id=None,
        )
        uid = await _admin_id(session)
        bin_a = await _make_loc(session, "Bin A", {"box": 1})
        bin_b = await _make_loc(session, "Bin B", {"box": 2})
        res = await _make_item(session, "R 1k", qty=4, loc=bin_a)
        uid2 = uid
        await InventoryService.adjust_stock(
            session, item_id=res.id, storage_location_id=bin_b.id, user_id=uid2, delta=10,
            reason=TransactionReason.INVENTORY,
        )
        cap = await _make_item(session, "C 10u", qty=1, loc=bin_b)
        project = await ProjectService.create_project(session, name="Amp", owner_user_id=uid)
        await ProjectService.add_bom_item(session, project.id, item_id=res.id, required_quantity=12)
        await ProjectService.add_bom_item(session, project.id, item_id=cap.id, required_quantity=3)
        project_id = project.id

    resp = await env["client"].post(
        f"/projects/{project_id}/checkout", data={"illuminate": "1"}, follow_redirects=False
    )
    assert resp.status_code == 303
    loc_header = resp.headers["location"]
    assert "checked_out=13" in loc_header and "short=1" in loc_header and "lit=2" in loc_header

    async with env["factory"]() as session:
        stocks = {
            (s.item_id, s.storage_location_id): s.quantity
            for s in (await session.execute(select(ItemStock))).scalars().all()
        }
        assert stocks[(res.id, bin_b.id)] == 0.0  # largest bin drained first (10)
        assert stocks[(res.id, bin_a.id)] == 2.0  # remaining 2 taken from bin A
        assert stocks[(cap.id, bin_b.id)] == 0.0

        txs = (
            await session.execute(
                select(StockTransaction).where(StockTransaction.reason == TransactionReason.PROJECT_CHECKOUT)
            )
        ).scalars().all()
        assert sorted(t.delta for t in txs) == [-10.0, -2.0, -1.0]
        assert all(t.note == "Project #%d: Amp" % project_id for t in txs)

        project = await session.get(Project, project_id)
        assert project.status == ProjectStatus.ACTIVE

    # Pick-by-Light lit every touched bin
    assert "http://10.0.0.5/?b=1&c=00e5ff" in calls["http"]
    assert "http://10.0.0.5/?b=2&c=00e5ff" in calls["http"]

    detail = await env["client"].get(loc_header)
    assert detail.status_code == 200
    assert "Checked out 13 unit(s) from stock." in detail.text


async def test_project_crud_views_and_bom_routes(env):
    client: AsyncClient = env["client"]
    index = await client.get("/projects")
    assert index.status_code == 200
    assert "No projects yet" in index.text

    created = await client.post("/projects/create", data={"name": "Synth", "description": "Eurorack VCO"}, follow_redirects=False)
    assert created.status_code == 303
    project_url = created.headers["location"].split("?")[0]
    project_id = int(project_url.rsplit("/", 1)[1])

    async with env["factory"]() as session:
        bin_a = await _make_loc(session, "Bin Synth")
        item = await _make_item(session, "TL072", qty=2, loc=bin_a)

    bad = await client.post(f"{project_url}/bom/add", data={"item_ref": "does-not-exist", "required_quantity": "1"}, follow_redirects=False)
    assert "error=item_not_found" in bad.headers["location"]
    bad_qty = await client.post(f"{project_url}/bom/add", data={"item_ref": item.code, "required_quantity": "0"}, follow_redirects=False)
    assert "error=invalid_quantity" in bad_qty.headers["location"]

    added = await client.post(f"{project_url}/bom/add", data={"item_ref": item.code, "required_quantity": "4", "notes": "U1, U2"}, follow_redirects=False)
    assert added.status_code == 303
    page = await client.get(project_url)
    assert page.status_code == 200
    assert "TL072" in page.text and 'data-bom-status="partial"' in page.text
    assert "Short by 2" in page.text

    async with env["factory"]() as session:
        bom = (await session.execute(select(ProjectBomItem).where(ProjectBomItem.project_id == project_id))).scalars().one()
        bom_id = bom.id

    upd = await client.post(f"{project_url}/bom/{bom_id}/update", data={"required_quantity": "2", "notes": "U1"}, follow_redirects=False)
    assert upd.status_code == 303
    page = await client.get(project_url)
    assert 'data-bom-status="ok"' in page.text and 'data-overall-status="ok"' in page.text

    status_upd = await client.post(f"{project_url}/update", data={"name": "Synth VCO", "description": "", "status": "completed"}, follow_redirects=False)
    assert status_upd.status_code == 303
    index = await client.get("/projects")
    assert "Synth VCO" in index.text and "Completed" in index.text

    removed = await client.post(f"{project_url}/bom/{bom_id}/delete", follow_redirects=False)
    assert removed.status_code == 303
    deleted = await client.post(f"{project_url}/delete", follow_redirects=False)
    assert deleted.status_code == 303 and deleted.headers["location"] == "/projects?deleted=1"
    assert (await client.get(project_url)).status_code == 404
