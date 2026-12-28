"""Sprint 3E tests: Issue #17 (Bambu Lab AMS/RFID & Home Assistant MQTT/Webhooks) and Issue #36 (Beaker Workshop Assistant & FTS5 Datasheets/E-Books).

All MQTT brokers, webhooks, LLM tool-calling loops, and SearXNG endpoints are mocked — 100% offline.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import time
import zipfile
import zlib

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    AiUsageLog,
    Item,
    Project,
    ProjectBomItem,
    RestockStatus,
    StockTransaction,
    TransactionReason,
    WikiPage,
)
from app.services import (
    AssistantService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    LocationHardwareService,
    ProjectService,
    RestockService,
    SettingsService,
    WikiIndexService,
)
from app.services.integrations import BambuService, HomeAssistantService


@pytest.fixture(autouse=True)
def _reset_sprint3e_overrides():
    BambuService.set_test_overrides(mqtt_poller=None)
    HomeAssistantService.set_test_overrides(mqtt_publisher=None, http_transport=None)
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)
    WikiIndexService.clear_stat_cache()
    yield
    BambuService.set_test_overrides(mqtt_poller=None)
    HomeAssistantService.set_test_overrides(mqtt_publisher=None, http_transport=None)
    AssistantService.set_test_overrides(llm_driver=None, http_transport=None)
    WikiIndexService.clear_stat_cache()


async def _setup_test_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    extra_env: dict[str, str] | None = None,
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_sprint3e.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("SECRET_KEY", "sprint3e-test-secret-key")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("BAMBU_ENABLED", "false")
    monkeypatch.setenv("HA_ENABLED", "false")
    monkeypatch.setenv("WEB_SEARCH_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    for k, v in (extra_env or {}).items():
        monkeypatch.setenv(k, v)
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
    return app, factory, data_dir


def _build_flate_pdf(title: str, lines: list[str]) -> bytes:
    """Create a valid PDF with a `/FlateDecode` compressed `BT ... ET` text stream."""
    escaped_lines = [
        ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") for ln in lines
    ]
    ops = ["BT", "/F1 12 Tf", "72 720 Td"]
    for idx, txt in enumerate(escaped_lines):
        if idx > 0:
            ops.append("0 -16 Td")
        ops.append(f"({txt}) Tj")
    ops.append("ET")
    stream_raw = "\n".join(ops).encode("utf-8")
    compressed = zlib.compress(stream_raw)
    esc_title = title.replace("(", "\\(").replace(")", "\\)")

    pdf = (
        b"%PDF-1.4\n"
        + f"1 0 obj << /Title ({esc_title}) >> endobj\n".encode("utf-8")
        + f"2 0 obj << /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
        + compressed
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    return pdf


def _build_minimal_epub(title: str, author: str, chapters: list[tuple[str, str]]) -> bytes:
    """Create a valid EPUB archive in memory with container.xml, OPF metadata/spine, and XHTML chapters."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )
        manifest_items = []
        spine_refs = []
        for idx, (ch_title, ch_body) in enumerate(chapters, start=1):
            fname = f"ch{idx}.xhtml"
            manifest_items.append(
                f'<item id="ch{idx}" href="{fname}" media-type="application/xhtml+xml"/>'
            )
            spine_refs.append(f'<itemref idref="ch{idx}"/>')
            zf.writestr(
                f"OEBPS/{fname}",
                f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>{ch_title}</title><style>body {{ font-family: serif; }}</style></head>
  <body><h1>{ch_title}</h1><p>{ch_body}</p></body>
</html>""",
            )
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>{title}</dc:title>
    <dc:creator>{author}</dc:creator>
    <dc:subject>Electronics</dc:subject>
  </metadata>
  <manifest>{''.join(manifest_items)}</manifest>
  <spine>{''.join(spine_refs)}</spine>
</package>""",
        )
    return buf.getvalue()


@pytest.mark.asyncio
async def test_issue17_bambu_ams_spool_matching_consumption_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, factory, _data_dir = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with factory() as session:
            # Verify disabled by default
            default_cfg = await SettingsService.get_effective_bambu_config(session)
            assert default_cfg.enabled is False

            shelf = await InventoryService.create_location(session, name="Filament Rack")
            spool_pla = await InventoryService.create_item(
                session,
                plugin_type="filament",
                name="Bambu PLA Basic Jade White",
                unit="g",
                min_quantity=150.0,
                storage_location_id=shelf.id,
                initial_quantity=800.0,
                user_id=1,
                attributes={
                    "material": "PLA",
                    "color_name": "Jade White",
                    "color_hex": "#FFFFFF",
                    "rfid_uid": "A1B2C3D4",
                    "tare_weight_g": 250.0,
                    "net_weight_g": 800.0,
                },
            )
            spool_petg = await InventoryService.create_item(
                session,
                plugin_type="filament",
                name="Workshop PETG Orange",
                unit="g",
                min_quantity=100.0,
                storage_location_id=shelf.id,
                initial_quantity=600.0,
                user_id=1,
                attributes={
                    "material": "PETG",
                    "color_name": "Signal Orange",
                    "color_hex": "#FF6600",
                    "tare_weight_g": 240.0,
                    "net_weight_g": 600.0,
                },
            )
            pla_id = int(spool_pla.id)
            petg_id = int(spool_petg.id)

        # Mock Bambu MQTT report: Slot 1 matches by RFID UID (remain 75% of 1000g => 750g -> -50g consumed);
        # Slot 2 matches by material+color_hex metadata with explicit finished job consumption (35.5g).
        bambu_mqtt_payload = json.dumps(
            {
                "print": {
                    "gcode_state": "FINISH",
                    "subtask_id": "job-42",
                    "ams": {
                        "tray_now": "1",
                        "ams": [
                            {
                                "id": "0",
                                "tray": [
                                    {
                                        "id": "0",
                                        "tag_uid": "a1:b2:c3:d4",
                                        "tray_type": "PLA",
                                        "tray_color": "FFFFFFFF",
                                        "tray_weight": "1000",
                                        "remain": 75,
                                    },
                                    {
                                        "id": "1",
                                        "tag_uid": "00000000",
                                        "tray_type": "PETG",
                                        "tray_color": "FF6600FF",
                                        "used_g": 35.5,
                                    },
                                ],
                            }
                        ],
                    },
                }
            }
        )

        polled_calls: list[dict[str, object]] = []

        async def _mock_poller(**kwargs):
            polled_calls.append(kwargs)
            return bambu_mqtt_payload

        BambuService.set_test_overrides(mqtt_poller=_mock_poller)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Configure Bambu Lab via /admin/settings/bambu
            save_resp = await client.post(
                "/admin/settings/bambu",
                data={
                    "enabled": "true",
                    "host": "192.168.1.90",
                    "port": "8883",
                    "serial": "01P00A39120001",
                    "access_code": "12345678",
                    "tls_present": "1",
                    "tls": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert save_resp.status_code == 200
            assert "Bambu Lab AMS settings saved" in save_resp.text

            # Trigger Poll AMS Now
            sync_resp = await client.post("/admin/integrations/bambu/sync")
            assert sync_resp.status_code == 200
            sync_json = sync_resp.json()
            assert sync_json["ok"] is True
            assert len(polled_calls) == 1
            assert polled_calls[0]["subscribe_topic"] == "device/01P00A39120001/report"
            assert polled_calls[0]["username"] == "bblp"

            ams_data = sync_json["ams"]
            assert len(ams_data["slots"]) == 4
            assert ams_data["slots"][0]["matched_item_id"] == pla_id
            assert ams_data["slots"][0]["current_net_g"] == pytest.approx(750.0)
            assert ams_data["slots"][1]["matched_item_id"] == petg_id
            assert ams_data["slots"][1]["current_net_g"] == pytest.approx(564.5)

            # Re-sending the exact same finished job_id must not double-deduct
            dup_resp = await client.post(
                "/api/integrations/bambu/event",
                json=json.loads(bambu_mqtt_payload),
            )
            assert dup_resp.status_code == 200
            assert dup_resp.json()["ams"]["slots"][1]["current_net_g"] == pytest.approx(564.5)

            # Verify /admin hardware view has config only, and /inventory?domain=filament renders AMS-A overview
            admin_resp = await client.get("/admin?tab=hardware")
            assert admin_resp.status_code == 200
            assert "Save Bambu Settings" in admin_resp.text
            assert "AMS Overview (Slots 1–4" not in admin_resp.text

            inv_ams_resp = await client.get("/inventory?domain=filament")
            assert inv_ams_resp.status_code == 200
            assert "AMS-A" in inv_ams_resp.text
            assert "Bambu PLA Basic Jade White" in inv_ams_resp.text

        # Verify StockTransaction entries were persisted
        async with factory() as session:
            txs = list(
                (
                    await session.execute(
                        select(StockTransaction).where(
                            StockTransaction.reason == TransactionReason.USAGE
                        )
                    )
                )
                .scalars()
                .all()
            )
            notes = [t.note or "" for t in txs]
            assert any("Bambu AMS Slot 1 (-50 g)" in n for n in notes)
            assert any("Bambu AMS Slot 2 (-35.5 g)" in n for n in notes)
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_issue17_home_assistant_mqtt_webhooks_and_fault_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, factory, _data_dir = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        published_mqtt: list[tuple[str, str, bool]] = []
        webhook_requests: list[tuple[str, dict[str, str], dict[str, object]]] = []

        async def _mock_mqtt_pub(**kwargs):
            for msg in kwargs.get("messages", []):
                published_mqtt.append(msg)

        def _mock_webhook_handler(request: httpx.Request) -> httpx.Response:
            webhook_requests.append(
                (
                    str(request.url),
                    dict(request.headers),
                    json.loads(request.content.decode("utf-8")),
                )
            )
            return httpx.Response(200, json={"status": "ok"})

        HomeAssistantService.set_test_overrides(
            mqtt_publisher=_mock_mqtt_pub,
            http_transport=httpx.MockTransport(_mock_webhook_handler),
        )

        async with factory() as session:
            # Disabled by default
            ha_default = await SettingsService.get_effective_ha_config(session)
            assert ha_default.enabled is False

            await SettingsService.save_ha_settings(
                session,
                enabled=True,
                mqtt_host="ha.local",
                mqtt_port=1883,
                topic_prefix="beaker",
                discovery_prefix="homeassistant",
                webhook_url="http://ha.local:8123/api/webhook/beaker-hook",
                webhook_secret="topsecret",
                notify_low_stock=True,
                notify_pick_by_light=True,
                user_id=1,
            )

            # 1. MQTT Discovery publish
            disc = await HomeAssistantService.publish_discovery(session)
            assert disc.ok is True
            disc_topics = [t for t, _, retain in published_mqtt if retain]
            assert "homeassistant/sensor/beaker_low_stock/config" in disc_topics
            assert "homeassistant/sensor/beaker_pick_by_light/config" in disc_topics

            # 2. Low-stock transition on InventoryService.adjust_stock triggers HA MQTT + signed Webhook
            loc = await InventoryService.create_location(session, name="Bin A1")
            await LocationHardwareService.save_location_config(
                session, loc.id, {"host": "192.168.1.50", "box": 4, "color": "#00e5ff"}
            )
            item = await InventoryService.create_item(
                session,
                name="10k 0805 Resistor",
                min_quantity=10.0,
                storage_location_id=loc.id,
                initial_quantity=15.0,
                user_id=1,
            )
            await InventoryService.adjust_stock(
                session,
                item_id=int(item.id),
                storage_location_id=int(loc.id),
                user_id=1,
                delta=-8.0,
                reason=TransactionReason.USAGE,
            )
            await RestockService.update_status(
                session,
                item_id=int(item.id),
                restock_status=RestockStatus.ORDERED,
                restock_note="Mouser PO-99",
            )

        # Let fire-and-forget tasks drain
        if HomeAssistantService._background_tasks:
            await asyncio.gather(*list(HomeAssistantService._background_tasks))

        event_types = [body["event"] for _, _, body in webhook_requests]
        assert "low_stock" in event_types
        assert "restock" in event_types
        assert all("x-beaker-signature" in {k.lower() for k in hdrs} for _, hdrs, _ in webhook_requests)
        assert any(t == "beaker/events/low_stock" for t, _, _ in published_mqtt)

        # 3. Strict Fault-Tolerance: a frozen/unreachable broker (10s hang) must NOT block inventory booking!
        async def _slow_broken_mqtt(**_kwargs):
            await asyncio.sleep(10.0)

        def _failing_webhook(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="Service Unavailable")

        HomeAssistantService.set_test_overrides(
            mqtt_publisher=_slow_broken_mqtt,
            http_transport=httpx.MockTransport(_failing_webhook),
        )

        async with factory() as session:
            loc2 = await InventoryService.create_location(session, name="Bin B2")
            item2 = await InventoryService.create_item(
                session,
                name="100nF MLCC",
                min_quantity=20.0,
                storage_location_id=loc2.id,
                initial_quantity=25.0,
                user_id=1,
            )
            t0 = time.perf_counter()
            await InventoryService.adjust_stock(
                session,
                item_id=int(item2.id),
                storage_location_id=int(loc2.id),
                user_id=1,
                delta=-10.0,
                reason=TransactionReason.USAGE,
            )
            booking_elapsed = time.perf_counter() - t0
            assert booking_elapsed < 0.5, "Inventory booking must never wait for MQTT/Webhook I/O"

            # Direct emit_event enforces the 3.0s hard timeout and swallows errors without raising
            ha_cfg = await SettingsService.get_effective_ha_config(session)
            t_emit = time.perf_counter()
            res = await HomeAssistantService.emit_event(
                ha_cfg, "low_stock", {"item_name": "100nF MLCC"}
            )
            emit_elapsed = time.perf_counter() - t_emit
            assert emit_elapsed < 3.8
            assert res.ok is False
            assert res.mqtt_ok is False
            assert res.webhook_ok is False
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_issue36_unified_fts5_document_index_datasheets_and_ebooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _app, factory, data_dir = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        # 1. Seed a cached PDF datasheet under <DATA_DIR>/attachments/datasheets/
        ds_dir = data_dir / "attachments" / "datasheets"
        ds_dir.mkdir(parents=True, exist_ok=True)
        pdf_bytes = _build_flate_pdf(
            "NE555 Precision Timer Datasheet",
            [
                "NE555P Precision Timer IC Specification",
                "Recommended supply voltage VCCfrom4V5to16V maximum 18V.",
                "Astable and monostable multivibrator oscillator operation.",
            ],
        )
        (ds_dir / "ne555_timer.pdf").write_bytes(pdf_bytes)

        # 2. Seed an EPUB technical book and a PDF handbook under <DATA_DIR>/literature/
        lit_dir = data_dir / "literature"
        lit_dir.mkdir(parents=True, exist_ok=True)
        epub_bytes = _build_minimal_epub(
            "Practical Operational Amplifiers",
            "Horowitz Lab",
            [
                (
                    "Chapter 1: Feedback & Slew Rate",
                    "Transimpedance photodiode amplifier stability requires a feedback compensation capacitor.",
                )
            ],
        )
        (lit_dir / "practical_opamps_9780521809269.epub").write_bytes(epub_bytes)
        (lit_dir / "mosfet_gate_drivers.pdf").write_bytes(
            _build_flate_pdf(
                "MOSFET Gate Drive Handbook",
                ["Bootstrap high-side gate driver deadtime shootthrough prevention."],
            )
        )

        async with factory() as session:
            loc = await InventoryService.create_location(session, name="IC Drawer")
            ne555 = await InventoryService.create_item(
                session,
                plugin_type="electronics",
                name="NE555P Timer IC",
                storage_location_id=loc.id,
                initial_quantity=12.0,
                user_id=1,
                attributes={"mpn": "NE555P", "manufacturer": "Texas Instruments", "package": "DIP-8"},
            )
            ne555.attachments = ["/attachments/datasheets/ne555_timer.pdf"]
            session.add(ne555)

            await InventoryService.create_item(
                session,
                plugin_type="literature",
                name="Practical Operational Amplifiers",
                unit="pcs",
                storage_location_id=loc.id,
                initial_quantity=1.0,
                user_id=1,
                attributes={"isbn": "9780521809269", "author": "Horowitz Lab"},
            )
            await WikiIndexService.save_page(
                session,
                slug="bench-psu-calibration",
                title="Bench PSU Calibration Note",
                body="Calibrate current shunt sense resistor with Kelvin fourwire measurement.",
            )
            stats = await WikiIndexService.sync_all(session, force=True)
            assert stats["datasheets_indexed"] == 1
            assert stats["books_indexed"] == 2
            assert stats["guides_indexed"] >= 1

            # Filtered searches per source_type
            ds_hits = await WikiIndexService.search_knowledge(
                session, "VCCfrom4V5to16V", source_type="datasheet"
            )
            assert len(ds_hits) == 1
            assert ds_hits[0].source_type == "datasheet"
            assert "NE555P" in ds_hits[0].title

            epub_hits = await WikiIndexService.search_knowledge(
                session, "Transimpedance photodiode", source_type="book"
            )
            assert len(epub_hits) == 1
            assert epub_hits[0].source_type == "book"
            assert "Practical Operational Amplifiers" in epub_hits[0].title

            pdf_book_hits = await WikiIndexService.search_knowledge(
                session, "shootthrough", source_type="book"
            )
            assert len(pdf_book_hits) == 1

            guide_hits = await WikiIndexService.search_knowledge(
                session, "Pick-by-Light", source_type="guide"
            )
            assert len(guide_hits) >= 1
            assert guide_hits[0].source_type == "user_guide"

            # Single unified search_knowledge(query, source_type=None) across all 4 sources
            await WikiIndexService.save_page(
                session,
                slug="ne555-astable-rig",
                title="NE555 Astable Test Rig",
                body="Breadboard oscillator using multivibrator timer configuration.",
            )
            unified = await WikiIndexService.search_knowledge(
                session, "multivibrator", source_type=None
            )
            unified_types = {h.source_type for h in unified}
            assert "datasheet" in unified_types
            assert "wiki" in unified_types
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_issue36_assistant_tools_rbac_confirmations_web_optin_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, factory, data_dir = await _setup_test_app(tmp_path, monkeypatch, auth_mode="local")
    try:
        # Prepare datasheet & workshop inventory
        ds_dir = data_dir / "attachments" / "datasheets"
        ds_dir.mkdir(parents=True, exist_ok=True)
        (ds_dir / "lm358.pdf").write_bytes(
            _build_flate_pdf("LM358 Dual Op-Amp", ["LM358 single-supply operational amplifier gainbandwidth 1MHz."])
        )

        async with factory() as session:
            admin_ctx = await AuthService.authenticate_password(
                session, username="admin", password="adminpass123"
            )
            roles = await AuthService.ensure_default_roles(session)
            guest_user = await AuthService.create_user(
                session,
                username="kiosk_visitor",
                display_name="Kiosk Visitor",
                role_id=int(roles["guest"].id),
                password="guestpass123",
            )
            admin_id = int(admin_ctx.id)
            guest_id = int(guest_user.id)

            loc = await InventoryService.create_location(session, name="SMD Shelf 1")
            await LocationHardwareService.save_location_config(
                session, loc.id, {"host": "192.168.1.77", "box": 2}
            )
            r4k7 = await InventoryService.create_item(
                session,
                plugin_type="electronics",
                name="Resistor 4.7k 0805 1%",
                min_quantity=50.0,
                storage_location_id=loc.id,
                initial_quantity=120.0,
                user_id=admin_id,
                attributes={"component_class": "resistor", "value": "4.7k", "package": "0805"},
            )
            lm358 = await InventoryService.create_item(
                session,
                plugin_type="electronics",
                name="LM358DR Dual Op-Amp",
                min_quantity=10.0,
                storage_location_id=loc.id,
                initial_quantity=3.0,
                user_id=admin_id,
                attributes={"mpn": "LM358DR", "package": "SOIC-8"},
            )
            lm358.attachments = ["/attachments/datasheets/lm358.pdf"]
            session.add(lm358)

            proj = await ProjectService.create_project(
                session, name="Audio Preamp", owner_user_id=admin_id
            )
            await ProjectService.add_bom_item(
                session, int(proj.id), item_id=int(lm358.id), required_quantity=6.0
            )
            await WikiIndexService.sync_all(session, force=True)

            loc_id = int(loc.id)
            r4k7_id = int(r4k7.id)
            lm358_id = int(lm358.id)
            proj_id = int(proj.id)

        # Deterministic mock LLM driver exercising both Read Tools and Controlled Action Tools
        async def _mock_driver(messages, tools, tool_runner, _cfg):
            user_prompt = str(messages[-1]["content"])
            tool_names = {t["name"] for t in tools}
            if "CHECK_ALL_READ_TOOLS" in user_prompt:
                r1 = await tool_runner("search_inventory", {"query": "LM358"})
                r2 = await tool_runner("get_location_contents", {"location_id": loc_id})
                r3 = await tool_runner("check_project_bom", {"project_id": proj_id})
                r4 = await tool_runner("search_knowledge", {"query": "gainbandwidth"})
                r5 = await tool_runner("get_beaker_help", {"topic": "Pick-by-Light"})
                r6 = await tool_runner(
                    "find_matching_parts_for_spec",
                    {"component_type": "resistor", "target_value": "4k7", "package": "0805"},
                )
                assert r1["ok"] and r1["count"] >= 1
                assert r2["ok"] and r2["location"]["name"] == "SMD Shelf 1"
                assert r3["ok"] and r3["shortage_count"] == 1
                assert r4["ok"] and any(h["source_type"] == "datasheet" for h in r4["hits"])
                assert r5["ok"]
                assert r6["ok"] and len(r6["exact_matches"]) >= 1
                return (
                    f"WebToolExposed={'web_search' in tool_names}; Shortages={r3['shortage_count']}",
                    120,
                    45,
                )

            if "PROPOSE_ALL_ACTIONS" in user_prompt:
                await tool_runner("trigger_pick_by_light", {"location_id": loc_id})
                await tool_runner("add_to_restock_list", {"item_id": r4k7_id, "qty": 200, "note": "Reel refill"})
                await tool_runner(
                    "create_project_draft",
                    {"name": "Blinky Timer", "items": [{"item_id": r4k7_id, "qty": 4}]},
                )
                await tool_runner(
                    "propose_wiki_page",
                    {
                        "slug": "lm358-preamp-notes",
                        "title": "LM358 Preamp Notes",
                        "markdown_content": "Single-supply biasing for [[item:" + str(lm358_id) + "]].",
                        "linked_item_ids": [lm358_id],
                    },
                )
                return ("Prepared 4 confirmation cards.", 90, 30)

            if "RUN_WEB_SEARCH" in user_prompt:
                ws = await tool_runner("web_search", {"query": "LM358 pinout"})
                return (f"web_ok={ws.get('ok')} count={ws.get('count', 0)}", 50, 20)

            return ("Ready.", 10, 5)

        def _mock_searxng(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "LM358 Datasheet Reference",
                            "url": "https://example.org/lm358",
                            "content": "Dual op-amp pinout specification",
                        }
                    ]
                },
            )

        AssistantService.set_test_overrides(
            llm_driver=_mock_driver,
            http_transport=httpx.MockTransport(_mock_searxng),
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Login as admin
            login_resp = await client.post(
                "/auth/login",
                data={"username": "admin", "password": "adminpass123"},
            )
            assert login_resp.status_code in (200, 303)

            # 1. Verify UI renders Global Ask Beaker Button + Slide-Over Drawer + Workbench Tools Tab
            dash_resp = await client.get("/")
            assert dash_resp.status_code == 200
            assert 'id="topbar-ask-beaker-btn"' in dash_resp.text
            assert 'id="ask-beaker-drawer"' in dash_resp.text
            assert 'id="wb-tab-ask_beaker"' in dash_resp.text
            assert 'id="wb-panel-ask_beaker"' in dash_resp.text
            assert 'data-testid="assistant-web-toggle"' in dash_resp.text

            # 2. Verify all 6 Read Tools + web_search disabled by default + AiUsageLog telemetry
            chat_read = await client.post(
                "/api/assistant/chat",
                json={"message": "CHECK_ALL_READ_TOOLS"},
            )
            assert chat_read.status_code == 200
            read_data = chat_read.json()
            assert "WebToolExposed=False" in read_data["reply"]
            assert "Shortages=1" in read_data["reply"]
            assert len(read_data["tool_calls"]) == 6
            assert len(read_data["citations"]) >= 3

            # 3. Verify Controlled Action Tools NEVER execute writes prior to explicit user confirmation!
            chat_act = await client.post(
                "/api/assistant/chat",
                json={"message": "PROPOSE_ALL_ACTIONS"},
            )
            assert chat_act.status_code == 200
            act_data = chat_act.json()
            proposals = {p["action_type"]: p for p in act_data["proposed_actions"]}
            assert set(proposals.keys()) == {
                "trigger_pick_by_light",
                "add_to_restock_list",
                "create_project_draft",
                "propose_wiki_page",
            }

            async with factory() as session:
                r_item = await session.get(Item, r4k7_id)
                assert r_item is not None and r_item.restock_status == RestockStatus.OK
                blinky = (
                    await session.execute(select(Project).where(Project.name == "Blinky Timer"))
                ).scalars().first()
                assert blinky is None
                wiki_draft = await session.get(WikiPage, "lm358-preamp-notes")
                assert wiki_draft is None
                logs = list((await session.execute(select(AiUsageLog))).scalars().all())
                assert any((lg.job_id or "").startswith("assist-") for lg in logs)

            # Confirm restock, project draft, and wiki page actions via /api/assistant/confirm
            for act_key in ("add_to_restock_list", "create_project_draft", "propose_wiki_page"):
                c_resp = await client.post(
                    "/api/assistant/confirm",
                    json={"confirm_token": proposals[act_key]["confirm_token"]},
                )
                assert c_resp.status_code == 200, c_resp.text
                assert c_resp.json()["ok"] is True

            async with factory() as session:
                r_item = await session.get(Item, r4k7_id)
                assert r_item is not None and r_item.restock_status == RestockStatus.NEEDED
                blinky = (
                    await session.execute(select(Project).where(Project.name == "Blinky Timer"))
                ).scalars().first()
                assert blinky is not None
                bom_rows = list(
                    (
                        await session.execute(
                            select(ProjectBomItem).where(ProjectBomItem.project_id == blinky.id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(bom_rows) == 1 and bom_rows[0].required_quantity == 4.0
                wiki_saved = await session.get(WikiPage, "lm358-preamp-notes")
                assert wiki_saved is not None

            # 4. Enable SearXNG Web Search Opt-In via /admin/settings/assistant and verify
            await client.post(
                "/admin/settings/assistant",
                data={"web_search_enabled": "true", "searxng_url": "http://searxng.local:8080"},
            )
            ws_resp = await client.post(
                "/api/assistant/chat",
                json={"message": "RUN_WEB_SEARCH"},
            )
            assert ws_resp.status_code == 200
            assert "web_ok=True count=1" in ws_resp.json()["reply"]

            # 5. RBAC Check: Switch to `guest` user (`kiosk_visitor`, lacks restock/project/wiki:write)
            await client.post("/api/auth/logout")
            g_login = await client.post(
                "/auth/login",
                data={"username": "kiosk_visitor", "password": "guestpass123"},
            )
            assert g_login.status_code in (200, 303)

            guest_act = await client.post(
                "/api/assistant/chat",
                json={"message": "PROPOSE_ALL_ACTIONS"},
            )
            assert guest_act.status_code == 200
            guest_proposals = [p["action_type"] for p in guest_act.json()["proposed_actions"]]
            # Guest only holds `hardware:trigger`, NOT `restock:manage`, `project:use`, or `wiki:write`!
            assert guest_proposals == ["trigger_pick_by_light"]

            # Attempting to replay Admin's confirmation token as Guest is rejected with 403
            hijack_resp = await client.post(
                "/api/assistant/confirm",
                json={"confirm_token": proposals["propose_wiki_page"]["confirm_token"]},
            )
            assert hijack_resp.status_code == 403
            assert guest_id != admin_id
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_native_openai_tool_loop_and_mqtt_wire_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify native OpenAI `/chat/completions` multi-turn tool-calling & MQTT 3.1.1 wire framing."""
    from app.services.integrations._mqtt import mqtt_publish_messages

    app, factory, _data_dir = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        # 1. Spin up an in-memory socketpair MQTT 3.1.1 broker to verify wire-level CONNECT + PUBLISH
        import socket

        c_sock, s_sock = socket.socketpair()
        received_packets: list[bytes] = []

        async def _fake_mqtt_broker():
            s_reader, s_writer = await asyncio.open_connection(sock=s_sock)
            try:
                connect_hdr = await s_reader.read(256)
                received_packets.append(connect_hdr)
                s_writer.write(bytes([0x20, 0x02, 0x00, 0x00]))  # CONNACK accepted
                await s_writer.drain()
                rest = await s_reader.read(2048)
                received_packets.append(rest)
            finally:
                s_writer.close()

        async def _pair_connect(_host: str, _port: int, ssl=None):
            return await asyncio.open_connection(sock=c_sock)

        broker_task = asyncio.create_task(_fake_mqtt_broker())
        await mqtt_publish_messages(
            host="127.0.0.1",
            port=1883,
            messages=[("beaker/events/test", '{"hello":"world"}', True)],
            username="ha_user",
            password="ha_pass",
            timeout=3.0,
            open_connection_fn=_pair_connect,
        )
        await broker_task

        wire_blob = b"".join(received_packets)
        assert b"MQTT" in wire_blob
        assert b"beaker/events/test" in wire_blob

        # 2. Native OpenAI tool-calling loop over mocked `/v1/chat/completions`
        async with factory() as session:
            loc = await InventoryService.create_location(session, name="Bench Drawer")
            await InventoryService.create_item(
                session,
                name="BC547B NPN Transistor",
                storage_location_id=loc.id,
                initial_quantity=42.0,
                user_id=1,
            )

        call_round = {"n": 0}

        def _mock_oai_handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            call_round["n"] += 1
            if call_round["n"] == 1:
                assert "tools" in payload
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_bc547",
                                            "type": "function",
                                            "function": {
                                                "name": "search_inventory",
                                                "arguments": json.dumps({"query": "BC547B"}),
                                            },
                                        }
                                    ],
                                }
                            }
                        ],
                        "usage": {"prompt_tokens": 80, "completion_tokens": 20},
                    },
                )
            # Round 2 receives role="tool" output
            tool_msgs = [m for m in payload["messages"] if m.get("role") == "tool"]
            assert len(tool_msgs) == 1
            assert "BC547B" in tool_msgs[0]["content"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "You have 42 pcs of BC547B NPN Transistor in Bench Drawer.",
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 110, "completion_tokens": 18},
                },
            )

        AssistantService.set_test_overrides(
            llm_driver=None,
            http_transport=httpx.MockTransport(_mock_oai_handler),
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Do we have BC547B in stock?"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert "42 pcs of BC547B" in data["reply"]
            assert data["tool_calls"][0]["tool"] == "search_inventory"
    finally:
        await dispose_engine()


async def test_ask_beaker_composer_sr_only_x_id_and_reactive_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for Ask Beaker composer layout (.sr-only + flex input),
    Alpine x-id label/input pairing, and reactive sharedAssistantStore for preset prompts.
    """
    import re
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    css_text = (repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    js_text = (repo_root / "app" / "static" / "js" / "beaker.js").read_text(encoding="utf-8")

    # 1. Verify .sr-only utility class and .assistant-input flex sizing in beaker.css
    sr_only_match = re.search(r"(?<![-\w])\.sr-only\s*\{([^}]*)\}", css_text)
    assert sr_only_match is not None, "Missing .sr-only rule in beaker.css"
    sr_only_body = sr_only_match.group(1)
    for prop in ("position: absolute", "width: 1px", "height: 1px", "clip: rect(0, 0, 0, 0)"):
        assert prop in sr_only_body

    input_match = re.search(r"\.assistant-input\s*\{([^}]*)\}", css_text)
    assert input_match is not None
    input_body = input_match.group(1)
    assert "flex: 1 1 auto" in input_body
    assert "min-width: 0" in input_body

    # 2. Verify rendered Ask Beaker composer forms carry x-id="['ask-beaker-input']"
    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/")
            assert resp.status_code == 200
            html = resp.text

        composer_forms = re.findall(r"<form\b[^>]*class=\"assistant-composer\"[^>]*>", html)
        assert len(composer_forms) >= 2
        for form_tag in composer_forms:
            assert "x-id=\"['ask-beaker-input']\"" in form_tag
        assert ':for="$id(\'ask-beaker-input\')"' in html
        assert ':id="$id(\'ask-beaker-input\')"' in html

        # 3. Verify sharedAssistantStore uses Alpine.reactive and preset usePrompt triggers reactive updates
        assert "Alpine.reactive(" in js_text

        if shutil.which("node"):
            node_script = """
(async () => {
  const fs = require("fs");
  const vm = require("vm");
  const jsSrc = fs.readFileSync("app/static/js/beaker.js", "utf8");
  let alpineInitCb = null;
  const registered = {};
  const sentPayloads = [];
  const draftObserved = [];
  const listeners = new Set();
  function makeReactive(obj) {
    if (!obj || typeof obj !== "object" || obj.__isProxy) return obj;
    return new Proxy(obj, {
      get(t, k, r) {
        if (k === "__isProxy") return true;
        const v = Reflect.get(t, k, r);
        return (v && typeof v === "object") ? makeReactive(v) : v;
      },
      set(t, k, v, r) {
        const res = Reflect.set(t, k, v, r);
        listeners.forEach((fn) => fn());
        return res;
      }
    });
  }
  const ctx = {
    console,
    setTimeout,
    clearTimeout,
    URLSearchParams,
    window: { location: { pathname: "/" }, matchMedia: () => ({ matches: false }), addEventListener() {} },
    document: {
      body: { getAttribute: () => null },
      addEventListener(ev, cb) { if (ev === "alpine:init") alpineInitCb = cb; },
      querySelectorAll: () => [],
      getElementById: () => null,
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    Alpine: {
      reactive: makeReactive,
      data(name, factory) { registered[name] = factory; },
    },
    fetch: async (url, opts) => {
      sentPayloads.push({ url, body: JSON.parse(opts.body) });
      return { ok: true, status: 200, json: async () => ({ reply: "All stock nominal", tool_calls: [], citations: [], proposed_actions: [] }) };
    },
  };
  ctx.window.document = ctx.document;
  ctx.window.localStorage = ctx.localStorage;
  vm.runInNewContext(jsSrc, ctx);
  alpineInitCb();
  const instA = registered.beakerAssistant();
  const instB = registered.beakerAssistant();
  instA.$nextTick = (fn) => fn();
  instA.$refs = {};
  listeners.add(() => { draftObserved.push(instB.draft); });
  await instA.usePrompt("Which components or filaments are currently low on stock?");
  if (!draftObserved.includes("Which components or filaments are currently low on stock?")) {
    throw new Error("usePrompt did not write reactive draft before sending");
  }
  if (sentPayloads.length !== 1 || sentPayloads[0].url !== "/api/assistant/chat") {
    throw new Error("sendMessage was not triggered");
  }
  if (instB.messages.length !== 2 || instB.messages[1].content !== "All stock nominal" || instB.sending !== false) {
    throw new Error("shared reactive messages/sending state broken");
  }
})().catch((e) => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                ["node", "--input-type=commonjs", "-e", node_script],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"Node reactivity check failed: {proc.stderr}"
    finally:
        await dispose_engine()


async def test_ask_beaker_gfm_markdown_rendering_xss_and_table_styles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify offline XSS-safe GFM Markdown rendering in Ask Beaker (assistant x-html vs user x-text)
    and compact typography/table styles in beaker.css.
    """
    import re
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    css_text = (repo_root / "app" / "static" / "css" / "beaker.css").read_text(encoding="utf-8")
    panel_tpl = (repo_root / "app" / "templates" / "partials" / "ask_beaker_panel.html").read_text(
        encoding="utf-8"
    )

    # 1. Template checks: assistant uses x-html="renderMarkdown(msg.content)", user remains x-text="msg.content"
    assert 'msg.role === \'assistant\'' in panel_tpl
    assert 'class="assistant-message-body" x-html="renderMarkdown(msg.content)"' in panel_tpl
    assert 'msg.role !== \'assistant\'' in panel_tpl
    assert 'class="assistant-msg-text" x-text="msg.content"' in panel_tpl

    # 2. CSS checks: .assistant-message-body typography & responsive GFM table styles
    assert ".assistant-message-body" in css_text
    table_wrap_match = re.search(
        r"\.assistant-message-body\s+\.assistant-table-wrap\s*\{([^}]*)\}", css_text
    )
    assert table_wrap_match is not None
    assert "overflow-x: auto" in table_wrap_match.group(1)

    table_match = re.search(r"\.assistant-message-body\s+table\s*\{([^}]*)\}", css_text)
    assert table_match is not None
    table_css = table_match.group(1)
    assert "width: 100%" in table_css
    assert "border-collapse: collapse" in table_css
    assert "font-size: 0.8125rem" in table_css

    cell_match = re.search(
        r"\.assistant-message-body\s+th,\s*\.assistant-message-body\s+td\s*\{([^}]*)\}",
        css_text,
    )
    assert cell_match is not None
    assert "border: 1px solid" in cell_match.group(1)

    # 3. Verify rendered page includes updated Ask Beaker panels (Drawer + Workbench Tools Tab) with zero CDNs
    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/")
            assert resp.status_code == 200
            html = resp.text
        assert html.count('x-html="renderMarkdown(msg.content)"') >= 2
        assert html.count('x-text="msg.content"') >= 2
        assert "cdn.jsdelivr.net" not in html
        assert "unpkg.com" not in html
    finally:
        await dispose_engine()

    # 4. Node VM tests for renderMarkdown() GFM features & XSS safety
    if shutil.which("node"):
        node_script = r"""
(() => {
  const fs = require("fs");
  const vm = require("vm");
  const jsSrc = fs.readFileSync("app/static/js/beaker.js", "utf8");
  let alpineInitCb = null;
  const registered = {};
  const ctx = {
    console,
    setTimeout,
    clearTimeout,
    URLSearchParams,
    window: { location: { pathname: "/" }, matchMedia: () => ({ matches: false }), addEventListener() {} },
    document: {
      body: { getAttribute: () => null },
      addEventListener(ev, cb) { if (ev === "alpine:init") alpineInitCb = cb; },
      querySelectorAll: () => [],
      getElementById: () => null,
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    Alpine: {
      reactive: (o) => o,
      data(name, factory) { registered[name] = factory; },
    },
  };
  ctx.window.document = ctx.document;
  ctx.window.localStorage = ctx.localStorage;
  vm.runInNewContext(jsSrc, ctx);
  alpineInitCb();
  const inst = registered.beakerAssistant();

  const mdSample = [
    "### Inventory ESP32_S3_DEVKIT",
    "Line one with **bold**, *italic*, `3.3V`, [Item](/items/42), and [Docs](https://example.com/esp32.pdf).",
    "Bare links: https://make-magazin.de/xab7, (see http://www.youtube.com/watch?v=oHkHUDTqtKE), and `https://literal.example/code`.",
    "Line two after break.",
    "",
    "| Board | Quantity | Pin |",
    "| :--- | ---: | :---: |",
    "| **ESP32-S3** | `12` | `SDA | 21` |",
    "| Nano \\| Rev3 | 4 | A4 |",
    "",
    "- **Point A** with `GPIO0`",
    "- Point B",
    "",
    "1. Step one",
    "   - Sub-item",
    "2. Step two",
    "",
    "```cpp",
    "const int PIN = 21; // <script>alert(1)</script>",
    "```",
  ].join("\n");

  const html = inst.renderMarkdown(mdSample);
  const mustContain = [
    "<h3>Inventory ESP32_S3_DEVKIT</h3>",
    "<strong>bold</strong>",
    "<em>italic</em>",
    '<code class="mono">3.3V</code>',
    '<a href="/items/42">Item</a>',
    '<a href="https://example.com/esp32.pdf" target="_blank" rel="noopener noreferrer">Docs</a>',
    '<a href="https://make-magazin.de/xab7" target="_blank" rel="noopener noreferrer">https://make-magazin.de/xab7</a>,',
    '(see <a href="http://www.youtube.com/watch?v=oHkHUDTqtKE" target="_blank" rel="noopener noreferrer">http://www.youtube.com/watch?v=oHkHUDTqtKE</a>)',
    '<code class="mono">https://literal.example/code</code>',
    "<br>Line two after break.</p>",
    '<div class="assistant-table-wrap"><table><thead><tr><th style="text-align: left;">Board</th><th style="text-align: right;">Quantity</th><th style="text-align: center;">Pin</th></tr></thead>',
    '<td style="text-align: center;"><code class="mono">SDA | 21</code></td>',
    '<td style="text-align: left;">Nano | Rev3</td>',
    '<ul><li><strong>Point A</strong> with <code class="mono">GPIO0</code></li><li>Point B</li></ul>',
    "<ol><li>Step one<ul><li>Sub-item</li></ul></li><li>Step two</li></ol>",
    '<pre><code class="mono" data-lang="cpp">const int PIN = 21; // &lt;script&gt;alert(1)&lt;/script&gt;</code></pre>',
  ];
  for (const expected of mustContain) {
    if (!html.includes(expected)) {
      throw new Error("Missing expected HTML fragment: " + expected + "\nGot:\n" + html);
    }
  }

  // XSS & Alpine directive injection tests
  const xssPayload = [
    '<script>alert("xss")</script>',
    '<img src=x onerror="alert(1)">',
    '<div x-init="alert(2)" @click="alert(3)">evil</div>',
    '[click](javascript:alert(4))',
    '[data](data:text/html,<script>alert(5)</script>)',
    '[proto](//evil.example/payload)',
  ].join("\n");
  const safeOut = inst.renderMarkdown(xssPayload);
  const actualTags = safeOut.match(/<\/?[a-zA-Z][^>]*>/g) || [];
  for (const tag of actualTags) {
    if (tag !== "<p>" && tag !== "</p>" && tag !== "<br>") {
      throw new Error("Unexpected HTML tag survived XSS sanitization: " + tag + "\nFull:\n" + safeOut);
    }
  }
})();
"""
        proc = subprocess.run(
            ["node", "--input-type=commonjs", "-e", node_script],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Node markdown check failed: {proc.stderr}"


def test_alembic_0019_assistant_messages_migration(tmp_path: Path) -> None:
    """Verify `alembic upgrade head` creates `assistant_messages` table and indexes cleanly on SQLite."""
    import os
    import sqlite3
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    mig_db = tmp_path / "alembic_0019_check.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{mig_db}"

    alembic_exe = Path(sys.executable).parent / "alembic"
    base_cmd = [str(alembic_exe)] if alembic_exe.exists() else [sys.executable, "-m", "alembic"]
    proc = subprocess.run(
        [*base_cmd, "upgrade", "head"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"alembic upgrade head failed: {proc.stderr}\n{proc.stdout}"

    conn = sqlite3.connect(str(mig_db))
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(assistant_messages)").fetchall()}
        assert {"id", "user_id", "role", "content", "tool_calls_json", "created_at"}.issubset(cols)
        idxs = {row[1] for row in conn.execute("PRAGMA index_list(assistant_messages)").fetchall()}
        assert "ix_assistant_messages_user_id" in idxs
        assert "ix_assistant_messages_created_at" in idxs
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_assistant_history_persistence_disabled_and_local_user_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify server-side SQLite persistence across sessions/devices in AUTH_MODE=disabled
    and strict per-user read/delete isolation in AUTH_MODE=local.
    """
    from app.models import AssistantMessage

    # 1. AUTH_MODE=disabled: persists under default system user across separate clients (device switch)
    app_dis, factory_dis, _ = await _setup_test_app(
        tmp_path / "dis", monkeypatch, auth_mode="disabled"
    )
    try:
        async with factory_dis() as session:
            loc = await InventoryService.create_location(session, name="Drawer A1")
            await InventoryService.create_item(
                session,
                plugin_type="electronics",
                name="NE555P Timer IC",
                storage_location_id=loc.id,
                initial_quantity=15.0,
                user_id=1,
            )

        async def _mock_driver_dis(messages, _tools, tool_runner, _cfg):
            prompt = str(messages[-1]["content"])
            if "NE555" in prompt:
                await tool_runner("search_inventory", {"query": "NE555"})
                return ("Found 15 pcs of **NE555P Timer IC** in Drawer A1.", 40, 18)
            return (f"Echo: {prompt}", 12, 8)

        AssistantService.set_test_overrides(llm_driver=_mock_driver_dis)

        async with AsyncClient(transport=ASGITransport(app=app_dis), base_url="http://device1") as dev1:
            empty_hist = await dev1.get("/api/assistant/history")
            assert empty_hist.status_code == 200
            assert empty_hist.json()["messages"] == []

            chat_resp = await dev1.post(
                "/api/assistant/chat",
                json={"message": "Do we have NE555 in stock?"},
            )
            assert chat_resp.status_code == 200

        # Simulate reload / second device reading the persisted history
        async with AsyncClient(transport=ASGITransport(app=app_dis), base_url="http://device2") as dev2:
            hist_resp = await dev2.get("/api/assistant/history")
            assert hist_resp.status_code == 200
            msgs = hist_resp.json()["messages"]
            assert len(msgs) == 2
            assert msgs[0]["role"] == "user"
            assert msgs[0]["content"] == "Do we have NE555 in stock?"
            assert msgs[1]["role"] == "assistant"
            assert "NE555P Timer IC" in msgs[1]["content"]
            assert any(tc["tool"] == "search_inventory" for tc in msgs[1]["tool_calls"])
            assert any(c["source_type"] == "inventory" for c in msgs[1]["citations"])
            assert msgs[1]["tool_calls_json"] is not None

            del_resp = await dev2.delete("/api/assistant/history")
            assert del_resp.status_code == 200
            assert del_resp.json()["deleted"] == 2

            after_del = await dev2.get("/api/assistant/history")
            assert after_del.status_code == 200
            assert after_del.json()["messages"] == []
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text

    # 2. AUTH_MODE=local: strict user isolation for GET & DELETE /api/assistant/history
    app_loc, factory_loc, _ = await _setup_test_app(
        tmp_path / "loc", monkeypatch, auth_mode="local"
    )
    try:
        async with factory_loc() as session:
            roles = await AuthService.ensure_default_roles(session)
            alice = await AuthService.create_user(
                session,
                username="alice_bench",
                display_name="Alice",
                role_id=int(roles["member"].id),
                password="alice_password_123",
            )
            bob = await AuthService.create_user(
                session,
                username="bob_bench",
                display_name="Bob",
                role_id=int(roles["member"].id),
                password="bob_password_123",
            )
            alice_id = int(alice.id)
            bob_id = int(bob.id)

        async def _mock_driver_loc(messages, _tools, _tool_runner, _cfg):
            return (f"Reply to: {messages[-1]['content']}", 15, 10)

        AssistantService.set_test_overrides(llm_driver=_mock_driver_loc)

        async with (
            AsyncClient(transport=ASGITransport(app=app_loc), base_url="http://alice") as c_alice,
            AsyncClient(transport=ASGITransport(app=app_loc), base_url="http://bob") as c_bob,
        ):
            r_la = await c_alice.post(
                "/auth/login",
                data={"username": "alice_bench", "password": "alice_password_123"},
            )
            assert r_la.status_code in (200, 303)
            r_lb = await c_bob.post(
                "/auth/login",
                data={"username": "bob_bench", "password": "bob_password_123"},
            )
            assert r_lb.status_code in (200, 303)

            await c_alice.post("/api/assistant/chat", json={"message": "Alice secret project query"})
            await c_bob.post("/api/assistant/chat", json={"message": "Bob resistor question"})

            # Alice sees only Alice's 2 messages; Bob sees only Bob's 2 messages
            h_alice = (await c_alice.get("/api/assistant/history")).json()["messages"]
            h_bob = (await c_bob.get("/api/assistant/history")).json()["messages"]
            assert len(h_alice) == 2
            assert all(m["user_id"] == alice_id for m in h_alice)
            assert "Alice secret project query" in h_alice[0]["content"]

            assert len(h_bob) == 2
            assert all(m["user_id"] == bob_id for m in h_bob)
            assert "Bob resistor question" in h_bob[0]["content"]

            # Bob clears his history -> Alice's history remains untouched in SQLite
            d_bob = await c_bob.delete("/api/assistant/history")
            assert d_bob.status_code == 200
            assert d_bob.json()["deleted"] == 2
            assert (await c_bob.get("/api/assistant/history")).json()["messages"] == []

            h_alice_after = (await c_alice.get("/api/assistant/history")).json()["messages"]
            assert len(h_alice_after) == 2
            assert h_alice_after[0]["content"] == "Alice secret project query"

            async with factory_loc() as session:
                remaining = list((await session.execute(select(AssistantMessage))).scalars().all())
                assert len(remaining) == 2
                assert all(r.user_id == alice_id for r in remaining)
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text


@pytest.mark.asyncio
async def test_ask_beaker_drawer_history_load_close_keep_user_switch_and_clear_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Ask Beaker drawer header clear button, de/en i18n keys, keeping messages on close/ESC,
    automatic history reload on user switch, and confirm-gated DELETE /api/assistant/history.
    """
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    de_locale = json.loads((repo_root / "app" / "locales" / "de.json").read_text(encoding="utf-8"))
    en_locale = json.loads((repo_root / "app" / "locales" / "en.json").read_text(encoding="utf-8"))

    assert de_locale["assistant"]["clear_chat"] == "Verlauf löschen"
    assert de_locale["assistant"]["clear_chat_confirm"]
    assert en_locale["assistant"]["clear_chat"] == "Clear chat"
    assert en_locale["assistant"]["clear_chat_confirm"]

    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            client.cookies.set("beaker_locale", "en")
            resp_en = await client.get("/")
            assert resp_en.status_code == 200
            assert 'data-testid="assistant-clear-history-btn"' in resp_en.text
            assert "Clear chat" in resp_en.text
            assert en_locale["assistant"]["clear_chat_confirm"] in resp_en.text

            client.cookies.set("beaker_locale", "de")
            resp_de = await client.get("/")
            assert resp_de.status_code == 200
            assert "Verlauf löschen" in resp_de.text
            assert de_locale["assistant"]["clear_chat_confirm"] in resp_de.text
    finally:
        await dispose_engine()

    if shutil.which("node"):
        node_script = """
(async () => {
  const fs = require("fs");
  const vm = require("vm");
  const jsSrc = fs.readFileSync("app/static/js/beaker.js", "utf8");
  let alpineInitCb = null;
  const registered = {};
  let currentUser = "alice";
  let confirmResult = false;
  const confirmCalls = [];
  const apiCalls = [];
  const serverHistories = {
    alice: [
      { id: 1, role: "user", content: "Check ESP32 stock", tool_calls: [], citations: [], proposed_actions: [] },
      { id: 2, role: "assistant", content: "Found 8 modules.", tool_calls: [{ tool: "search_inventory" }], citations: [{ source_type: "inventory", title: "ESP32", url: "/items/7" }], proposed_actions: [] },
    ],
    bob: [
      { id: 3, role: "user", content: "Bob question", tool_calls: [], citations: [], proposed_actions: [] },
    ],
  };

  function makeReactive(obj) {
    if (!obj || typeof obj !== "object" || obj.__isProxy) return obj;
    return new Proxy(obj, {
      get(t, k, r) {
        if (k === "__isProxy") return true;
        const v = Reflect.get(t, k, r);
        return (v && typeof v === "object") ? makeReactive(v) : v;
      },
      set(t, k, v, r) { return Reflect.set(t, k, v, r); }
    });
  }

  const ctx = {
    console,
    setTimeout,
    clearTimeout,
    URLSearchParams,
    window: {
      location: { pathname: "/" },
      innerWidth: 1280,
      matchMedia: () => ({ matches: false }),
      addEventListener() {},
      confirm(msg) {
        confirmCalls.push(msg);
        return confirmResult;
      },
    },
    document: {
      body: {
        getAttribute(attr) {
          if (attr === "data-current-user") return currentUser;
          return null;
        },
      },
      addEventListener(ev, cb) { if (ev === "alpine:init") alpineInitCb = cb; },
      querySelectorAll: () => [],
      getElementById: () => null,
    },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    Alpine: {
      reactive: makeReactive,
      data(name, factory) { registered[name] = factory; },
    },
    fetch: async (url, opts = {}) => {
      const method = (opts.method || "GET").toUpperCase();
      apiCalls.push({ method, url, user: currentUser });
      if (url === "/api/assistant/history" && method === "GET") {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, messages: serverHistories[currentUser] || [] }),
        };
      }
      if (url === "/api/assistant/history" && method === "DELETE") {
        serverHistories[currentUser] = [];
        return { ok: true, status: 200, json: async () => ({ ok: true, deleted: 2 }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    },
  };
  ctx.window.document = ctx.document;
  ctx.window.localStorage = ctx.localStorage;
  vm.runInNewContext(jsSrc, ctx);
  alpineInitCb();

  const shell = registered.appShell(false, "", false);
  const drawerHeaderAssist = registered.beakerAssistant();
  const panelAssist = registered.beakerAssistant();
  drawerHeaderAssist.$nextTick = (fn) => fn();
  panelAssist.$nextTick = (fn) => fn();
  drawerHeaderAssist.$refs = {};
  panelAssist.$refs = {};

  // 1. Multiple instances initializing deduplicate GET /api/assistant/history to 1 call
  await Promise.all([drawerHeaderAssist.loadHistory(), panelAssist.loadHistory()]);
  const getCalls1 = apiCalls.filter((c) => c.method === "GET" && c.url === "/api/assistant/history");
  if (getCalls1.length !== 1) {
    throw new Error("Expected 1 deduplicated GET /api/assistant/history, got " + getCalls1.length);
  }
  if (panelAssist.messages.length !== 2 || panelAssist.messages[1].tool_calls[0].tool !== "search_inventory") {
    throw new Error("History messages and tool_calls not restored");
  }

  // 2. Opening & closing drawer via closeAssistantDrawer() (x / backdrop) and Escape keeps messages intact
  shell.openAssistantDrawer();
  if (shell.assistantDrawerOpen !== true) throw new Error("Drawer should open");
  shell.closeAssistantDrawer();
  if (shell.assistantDrawerOpen !== false || panelAssist.messages.length !== 2) {
    throw new Error("Closing drawer via x/backdrop must keep messages");
  }
  shell.openAssistantDrawer();
  shell.onGlobalKeydown({ key: "Escape" });
  if (shell.assistantDrawerOpen !== false || panelAssist.messages.length !== 2) {
    throw new Error("Closing drawer via ESC must keep messages");
  }

  // 3. Cancelling confirm() aborts DELETE and preserves messages
  confirmResult = false;
  const clearedCancel = await drawerHeaderAssist.clearChat("Delete your entire Ask Beaker chat history?");
  if (clearedCancel !== false || panelAssist.messages.length !== 2) {
    throw new Error("Cancelled confirm should not clear messages");
  }
  if (apiCalls.some((c) => c.method === "DELETE")) {
    throw new Error("Cancelled confirm must not send DELETE");
  }

  // 4. Accepting confirm() sends DELETE /api/assistant/history and empties messages
  confirmResult = true;
  const clearedOk = await drawerHeaderAssist.clearChat("Delete your entire Ask Beaker chat history?");
  if (clearedOk !== true || panelAssist.messages.length !== 0) {
    throw new Error("Accepted confirm should clear messages so starter prompts reappear");
  }
  if (confirmCalls.length !== 2) {
    throw new Error("Expected window.confirm to be invoked twice");
  }

  // 5. Switching user reloads the new user's isolated history on openAssistantDrawer()
  currentUser = "bob";
  shell.openAssistantDrawer();
  await panelAssist.loadHistory();
  if (panelAssist.messages.length !== 1 || panelAssist.messages[0].content !== "Bob question") {
    throw new Error("User switch did not load Bob's history");
  }
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "--input-type=commonjs", "-e", node_script],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Node drawer history test failed: {proc.stderr}"


@pytest.mark.asyncio
async def test_assistant_url_allowlist_and_empty_tool_guardrail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify per-turn URL allowlist preserves tool URLs, neutralizes fabricated URLs,
    and annotates empty tool results with `No matches found`.
    """
    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    observed_tool_results: list[dict[str, Any]] = []

    async def _fake_driver(messages, tools, tool_runner, cfg):
        empty_inv = await tool_runner("search_inventory", {"query": "nonexistent_xyz_part"})
        observed_tool_results.append(empty_inv)
        # Simulate a tool result containing a verified external URL
        with monkeypatch.context() as mp:
            async def _mock_exec(cls, session, current_user, tool_name, tool_args, **kwargs):
                return {
                    "ok": True,
                    "count": 1,
                    "results": [
                        {"title": "NE555 Datasheet", "url": "https://verified.example.org/ne555.pdf"}
                    ],
                }
            mp.setattr(AssistantService, "execute_tool", classmethod(_mock_exec))
            await tool_runner("search_knowledge", {"query": "NE555"})

        reply = (
            "Hier ist das [Datenblatt](https://verified.example.org/ne555.pdf), "
            "ein interner Link /items/42 und ein erfundener Link "
            "[Fake](https://hallucinated.bad.example/foo) sowie https://invented.invalid/bar."
        )
        return reply, 20, 30

    AssistantService.set_test_overrides(llm_driver=_fake_driver)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Suche NE555", "locale": "de"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert observed_tool_results[0].get("message") == "No matches found"
            assert "https://verified.example.org/ne555.pdf" in data["reply"]
            assert "/items/42" in data["reply"]
            assert "https://hallucinated.bad.example/foo" not in data["reply"]
            assert "https://invented.invalid/bar" not in data["reply"]
            assert "(Link nicht verifiziert)" in data["reply"]
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text


@pytest.mark.asyncio
async def test_assistant_threads_crud_isolation_and_max_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify multi-thread CRUD, strict user_id isolation, auto-title, and max_threads_per_user=10 cap."""
    app, factory_loc, _ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="local")

    async def _fake_driver(messages, tools, tool_runner, cfg):
        return "Alles klar.", 10, 10

    AssistantService.set_test_overrides(llm_driver=_fake_driver)

    try:
        async with factory_loc() as session:
            roles = await AuthService.ensure_default_roles(session)
            await AuthService.create_user(
                session,
                username="alice_t",
                display_name="Alice T",
                role_id=int(roles["member"].id),
                password="Pass1234!",
            )
            await AuthService.create_user(
                session,
                username="bob_t",
                display_name="Bob T",
                role_id=int(roles["member"].id),
                password="Pass1234!",
            )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c1, AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as c2:
            r1 = await c1.post("/auth/login", data={"username": "alice_t", "password": "Pass1234!"})
            assert r1.status_code in (200, 303)
            r2 = await c2.post("/auth/login", data={"username": "bob_t", "password": "Pass1234!"})
            assert r2.status_code in (200, 303)

            # Create 12 threads for alice -> auto-cap keeps 10 newest
            created_ids: list[int] = []
            for idx in range(1, 13):
                cr = await c1.post("/api/assistant/threads", json={"title": f"Thread {idx}"})
                assert cr.status_code == 200
                created_ids.append(cr.json()["thread"]["id"])

            list_resp = await c1.get("/api/assistant/threads")
            assert list_resp.status_code == 200
            threads = list_resp.json()["threads"]
            assert len(threads) == 10
            remaining_ids = {t["id"] for t in threads}
            assert created_ids[0] not in remaining_ids
            assert created_ids[1] not in remaining_ids
            assert created_ids[-1] in remaining_ids

            # Bob cannot see or delete Alice's thread
            bob_threads = await c2.get("/api/assistant/threads")
            assert bob_threads.status_code == 200
            assert bob_threads.json()["threads"] == []

            bob_del = await c2.delete(f"/api/assistant/threads/{created_ids[-1]}")
            assert bob_del.status_code == 404

            # Auto-title on first message in a fresh default thread
            new_th = await c1.post("/api/assistant/threads", json={})
            assert new_th.status_code == 200
            tid = new_th.json()["thread"]["id"]

            chat_resp = await c1.post(
                "/api/assistant/chat",
                json={"message": "Prüfe bitte meinen ESP32 Bestand in Kiste A", "thread_id": tid, "locale": "de"},
            )
            assert chat_resp.status_code == 200
            assert chat_resp.json()["thread_id"] == tid

            hist_resp = await c1.get(f"/api/assistant/history?thread_id={tid}")
            assert hist_resp.status_code == 200
            assert len(hist_resp.json()["messages"]) == 2

            updated_threads = (await c1.get("/api/assistant/threads")).json()["threads"]
            matched = [t for t in updated_threads if t["id"] == tid]
            assert len(matched) == 1
            assert matched[0]["title"].startswith("Prüfe bitte meinen ESP32 Bestand")

            # Delete thread
            del_resp = await c1.delete(f"/api/assistant/threads/{tid}")
            assert del_resp.status_code == 200
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text


@pytest.mark.asyncio
async def test_assistant_tool_calls_json_steps_and_thinking_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify tool_calls_json persists step duration_ms, status_label, errors, and <think> blocks."""
    from sqlalchemy import select
    from app.database import get_session_factory
    from app.models import AssistantMessage

    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")

    async def _fake_driver(messages, tools, tool_runner, cfg):
        await tool_runner("search_inventory", {"query": "resistor"})
        await tool_runner("web_search", {"query": "ne555"})  # disabled -> error
        return "<think>First check inventory, then web.</think>\nHier ist das Ergebnis.", 15, 25

    AssistantService.set_test_overrides(llm_driver=_fake_driver)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post(
                "/api/assistant/chat",
                json={"message": "Finde Widerstände", "locale": "de"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["reply"] == "Hier ist das Ergebnis."
            assert data["thinking"] == "First check inventory, then web."
            assert len(data["tool_calls"]) == 2
            assert data["tool_calls"][0]["tool"] == "search_inventory"
            assert data["tool_calls"][0]["ok"] is True
            assert data["tool_calls"][0]["duration_ms"] >= 1
            assert "Treffer" in data["tool_calls"][0]["status_label"]
            assert data["tool_calls"][1]["tool"] == "web_search"
            assert data["tool_calls"][1]["ok"] is False
            assert data["tool_calls"][1]["error"] == "web_search_disabled"

        sf = get_session_factory()
        async with sf() as session:
            row = (
                await session.execute(
                    select(AssistantMessage).where(AssistantMessage.role == "assistant").order_by(AssistantMessage.id.desc())
                )
            ).scalar_one()
            assert isinstance(row.tool_calls_json, dict)
            assert row.tool_calls_json["thinking"] == "First check inventory, then web."
            assert len(row.tool_calls_json["tool_calls"]) == 2
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text


@pytest.mark.asyncio
async def test_assistant_smart_thread_title_heuristic_and_llm_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify lead-in stripping heuristic and background LLM title refinement."""
    from app.database import get_session_factory
    from app.models import AssistantThread

    # 1. Heuristic lead-in stripping
    assert (
        AssistantService._generate_thread_title(
            "Ich möchte gerne die Smarten Werkstattboxen aus dem make magazin nachbauen."
        )
        == "Smarten Werkstattboxen aus dem make magazin…"
    )
    assert (
        AssistantService._generate_thread_title(
            "Can you please find the NE555 datasheet?"
        )
        == "NE555 datasheet"
    )
    assert AssistantService._clean_llm_thread_title('<think>hmm</think>\n"Smarte Werkstattboxen".') == "Smarte Werkstattboxen"

    # 2. Background LLM refinement (only updates if not manually renamed)
    app, *_ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")

    async def _fake_driver(messages, tools, tool_runner, cfg):
        if not tools and messages and messages[0].get("role") == "system":
            return '"Smarte Werkstattboxen (Make)"', 10, 5
        return "Hier sind die Infos zu den Werkstattboxen.", 20, 15

    AssistantService.set_test_overrides(llm_driver=_fake_driver)
    try:
        sf = get_session_factory()
        async with sf() as session:
            t1 = AssistantThread(user_id=None, title="Smarten Werkstattboxen aus dem make magazin…")
            t2 = AssistantThread(user_id=None, title="Mein eigener Titel")
            session.add_all([t1, t2])
            await session.commit()
            t1_id = int(t1.id or 0)
            t2_id = int(t2.id or 0)

        await AssistantService._refine_thread_title_with_llm(
            t1_id,
            "Smarten Werkstattboxen aus dem make magazin…",
            "Ich möchte gerne die Smarten Werkstattboxen nachbauen.",
            "Hier sind die Infos.",
            locale="de",
        )
        await AssistantService._refine_thread_title_with_llm(
            t2_id,
            "Alter Titel",
            "Test",
            "Antwort",
            locale="de",
        )

        async with sf() as session:
            r1 = await session.get(AssistantThread, t1_id)
            r2 = await session.get(AssistantThread, t2_id)
            assert r1 is not None and r1.title == "Smarte Werkstattboxen (Make)"
            assert r2 is not None and r2.title == "Mein eigener Titel"
    finally:
        AssistantService.set_test_overrides(llm_driver=None)
        await dispose_engine()


@pytest.mark.asyncio
async def test_assistant_save_turn_schedules_background_title_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify `save_turn` on a new thread schedules title refinement without `asyncio` NameError."""
    import asyncio
    from app.database import dispose_engine, get_session_factory, init_db
    from app.services.assistant_service import AssistantReply, AssistantService
    from app.services.auth_service import CurrentUserContext

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/beaker_save_turn.db")
    get_settings.cache_clear()
    await dispose_engine()
    await init_db()

    user = CurrentUserContext(user_id=None, username="admin", role_name="admin", permissions={"*"})
    outcome = AssistantReply(reply="Hier sind passende Widerstände.", status="ok")
    try:
        sf = get_session_factory()
        async with sf() as session:
            tid = await AssistantService.save_turn(
                session,
                user,
                user_message="Welche 10k Widerstände sind im Lager?",
                outcome=outcome,
                thread_id=None,
                locale="de",
            )
            assert tid > 0
        await asyncio.sleep(0)
        assert "name 'asyncio' is not defined" not in caplog.text
    finally:
        for t in list(AssistantService._background_title_tasks):
            t.cancel()
        await dispose_engine()


def test_extract_gemini_text_skips_function_call_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Verify `_extract_gemini_text` reads parts directly without triggering google-genai `.text` warnings."""
    from google.genai import types
    from app.services.assistant_service import AssistantService

    resp = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(text="internal thought", thought=True),
                        types.Part(
                            function_call=types.FunctionCall(name="search_inventory", args={"q": "10k"})
                        ),
                        types.Part(text="Suche im Lager..."),
                    ],
                )
            )
        ]
    )
    with caplog.at_level("WARNING"):
        extracted = AssistantService._extract_gemini_text(resp)

    assert extracted == "Suche im Lager..."
    assert "non-text parts" not in caplog.text
