from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AiUsageLog, PcbAnalysis, ProjectAsset, ProjectLink, ProjectSnapshot, Role, TransactionReason, User
from app.services import AuthService, InventoryService, LLMService, ProjectService, WikiIndexService


def _make_test_jpeg_bytes(width: int = 640, height: int = 420, color: tuple[int, int, int] = (18, 92, 62)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


async def _login_client(app: Any, username: str, password: str = "pass123") -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    resp = await client.post(
        "/auth/login",
        data={"username": username, "password": password, "next": "/"},
    )
    assert resp.status_code in (200, 302, 303)
    return client


@pytest.fixture()
async def sprint3a_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_sprint3a.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()

    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

        roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
        alice = User(
            username="alice",
            display_name="Alice Owner",
            role_id=roles["maintainer"].id,
            password_hash=AuthService.hash_secret("pass123"),
            is_active=True,
        )
        bob = User(
            username="bob",
            display_name="Bob Editor",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass123"),
            is_active=True,
        )
        viewer_user = User(
            username="vera",
            display_name="Vera Viewer",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass123"),
            is_active=True,
        )
        outsider = User(
            username="oscar",
            display_name="Oscar Outsider",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass123"),
            is_active=True,
        )
        session.add_all([alice, bob, viewer_user, outsider])
        await session.commit()
        for u in (alice, bob, viewer_user, outsider):
            await session.refresh(u)

        smd_bin = await InventoryService.create_location(
            session,
            name="SMD Bin R1",
            description="Regulators & Passives",
        )
        ldo_item = await InventoryService.create_item(
            session,
            name="AMS1117-3.3 LDO Regulator",
            user_id=alice.id,
            plugin_type="electronics",
            unit="pcs",
            storage_location_id=smd_bin.id,
            initial_quantity=12,
            attributes={
                "mpn": "AMS1117-3.3",
                "package": "SOT-223",
                "datasheet_url": "https://example.org/datasheets/ams1117.pdf",
            },
        )
        cap_item = await InventoryService.create_item(
            session,
            name="100 nF 0603 MLCC",
            user_id=alice.id,
            plugin_type="electronics",
            unit="pcs",
            storage_location_id=smd_bin.id,
            initial_quantity=50,
            attributes={"value": "100nF", "package": "0603", "component_class": "capacitor"},
        )

        project = await ProjectService.create_project(
            session,
            name="ESP32 Sensor Gateway",
            description="Phase 3 Sprint 3A test project",
            owner_user_id=alice.id,
            visibility="private",
        )
        await ProjectService.add_collaborator(session, project.id, user_id=bob.id, role="editor")
        await ProjectService.add_collaborator(session, project.id, user_id=viewer_user.id, role="viewer")
        await ProjectService.add_bom_item(
            session,
            project.id,
            item_id=ldo_item.id,
            required_quantity=2,
            notes="U3",
        )

        env_info = {
            "data_dir": data_dir,
            "alice_id": alice.id,
            "bob_id": bob.id,
            "vera_id": viewer_user.id,
            "oscar_id": outsider.id,
            "bin_id": smd_bin.id,
            "ldo_id": ldo_item.id,
            "cap_id": cap_item.id,
            "project_id": project.id,
        }

    app = create_app()
    try:
        yield app, env_info
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.anyio
async def test_issue44_pcb_inspector_v2_vision_crud_traces_silkscreen_and_rbac(
    sprint3a_env: tuple[Any, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
):
    app, info = sprint3a_env
    alice_client = await _login_client(app, "alice")
    vera_client = await _login_client(app, "vera")
    oscar_client = await _login_client(app, "oscar")

    try:
        # 1. Workspace page & sidebar navigation render cleanly
        ws_resp = await alice_client.get("/tools/pcb-inspector")
        assert ws_resp.status_code == 200
        assert 'data-testid="pcb-inspector-workspace"' in ws_resp.text
        assert 'id="sidebar-nav-pcb-inspector"' in ws_resp.text
        assert "Marking Loupe" in ws_resp.text
        assert "↻ 90°" in ws_resp.text

        # 2. Vision-LLM structured output analysis with uploaded PCB JPEG
        async def _fake_structured_json(*args, **kwargs):
            session = args[-1] if args else kwargs["session"]
            session.add(
                AiUsageLog(
                    job_id="pcb-mock-job",
                    provider="gemini",
                    model="gemini-2.5-flash",
                    prompt_tokens=310,
                    completion_tokens=190,
                    total_tokens=500,
                    duration_ms=420,
                )
            )
            await session.commit()
            return {
                "board_title": "ESP32-S3 Custom Carrier",
                "board_revision": "Rev 2.1",
                "board_summary": "Carrier PCB with 3.3V LDO and USB-UART bridge.",
                "components": [
                    {
                        "ocr_text": "AMS1117\n3.3",
                        "designator": "U3",
                        "part_name": "AMS1117-3.3",
                        "mpn": "AMS1117-3.3",
                        "package": "SOT-223",
                        "value": "3.3V",
                        "role": "3.3V LDO Regulator",
                        "component_class": "ic",
                        "ymin": 0.40,
                        "xmin": 0.20,
                        "ymax": 0.58,
                        "xmax": 0.36,
                        "confidence": 0.96,
                    },
                    {
                        "ocr_text": "FT231XS",
                        "designator": "U4",
                        "part_name": "FT231XS-R",
                        "mpn": "FT231XS-R",
                        "package": "SSOP-20",
                        "value": None,
                        "role": "USB Full-Speed UART",
                        "component_class": "ic",
                        "ymin": 0.60,
                        "xmin": 0.45,
                        "ymax": 0.76,
                        "xmax": 0.62,
                        "confidence": 0.93,
                    },
                ],
                "silkscreen_markers": [
                    {"label": "BOOT", "kind": "pin", "ymin": 0.80, "xmin": 0.62, "ymax": 0.88, "xmax": 0.76},
                    {"label": "3V3", "kind": "power", "ymin": 0.12, "xmin": 0.06, "ymax": 0.18, "xmax": 0.16},
                    {"label": "GND", "kind": "power", "ymin": 0.74, "xmin": 0.06, "ymax": 0.80, "xmax": 0.16},
                    {"label": "TP_VREF", "kind": "test_point", "ymin": 0.30, "xmin": 0.78, "ymax": 0.36, "xmax": 0.88},
                ],
            }

        monkeypatch.setenv("LLM_PROVIDER", "gemini")
        monkeypatch.setenv("LLM_API_KEY", "test-gemini-key")
        get_settings.cache_clear()
        monkeypatch.setattr(LLMService, "call_structured_json", _fake_structured_json)

        pcb_jpg = _make_test_jpeg_bytes()
        analyze_resp = await alice_client.post(
            "/api/pcb-inspector/analyze",
            files={"file": ("carrier_pcb.jpg", pcb_jpg, "image/jpeg")},
            data={"board_query": "ESP32-S3 Carrier", "project_id": str(info["project_id"])},
        )
        assert analyze_resp.status_code == 200
        analyzed = analyze_resp.json()["analysis"]
        assert analyzed["board_title"] == "ESP32-S3 Custom Carrier"
        assert analyzed["board_revision"] == "Rev 2.1"
        assert analyzed["analysis_source"] == "vision_llm"
        assert analyzed["image_path"].startswith("/uploads/pcb_")
        assert analyzed["in_stock_count"] == 1
        assert analyzed["missing_count"] == 1

        silk_labels = {m["label"] for m in analyzed["silkscreen_markers"]}
        assert {"BOOT", "3V3", "GND", "TP_VREF"}.issubset(silk_labels)
        boot_mark = next(m for m in analyzed["silkscreen_markers"] if m["label"] == "BOOT")
        assert 0.60 <= boot_mark["x"] <= 0.78
        assert 0.80 <= boot_mark["y"] <= 0.89

        # 3. Persist PcbAnalysis with manual trace overlays + diagnostic Markdown notes
        analyzed["components"][0]["notes"] = "Measured 3.302V clean output under 250mA load"
        save_payload = {
            "title": analyzed["board_title"],
            "board_revision": analyzed["board_revision"],
            "board_summary": analyzed["board_summary"],
            "project_id": info["project_id"],
            "image_path": analyzed["image_path"],
            "components": analyzed["components"],
            "silkscreen_markers": analyzed["silkscreen_markers"],
            "trace_overlays": [
                {
                    "id": "trace-vcc",
                    "net_label": "Pin 5 -> R12 -> GND",
                    "color": "#22d3ee",
                    "points": [
                        {"x": 0.28, "y": 0.48, "pin_label": "Pin 5"},
                        {"x": 0.44, "y": 0.52, "pin_label": "R12"},
                        {"x": 0.11, "y": 0.77, "pin_label": "GND"},
                    ],
                    "notes": "0.42V Schottky drop OK",
                    "visible": True,
                }
            ],
            "notes_md": "## Reverse Engineering Findings\n- Boot strap resistor verified.",
            "analysis_source": "vision_llm",
        }
        create_resp = await alice_client.post("/api/pcb-inspector/analyses", json=save_payload)
        assert create_resp.status_code == 201
        analysis_id = create_resp.json()["analysis"]["id"]
        assert analysis_id is not None

        # 4. RBAC verification: Outsider gets 403; Project Viewer can GET & export CSV, but gets 403 on PUT/DELETE
        oscar_get = await oscar_client.get(f"/api/pcb-inspector/analyses/{analysis_id}")
        assert oscar_get.status_code == 403

        vera_get = await vera_client.get(f"/api/pcb-inspector/analyses/{analysis_id}")
        assert vera_get.status_code == 200
        vera_data = vera_get.json()["analysis"]
        assert vera_data["can_edit"] is False
        assert vera_data["trace_overlays"][0]["net_label"] == "Pin 5 -> R12 -> GND"
        assert "Boot strap resistor" in vera_data["notes_md"]

        vera_put = await vera_client.put(f"/api/pcb-inspector/analyses/{analysis_id}", json=save_payload)
        assert vera_put.status_code == 403
        vera_del = await vera_client.delete(f"/api/pcb-inspector/analyses/{analysis_id}")
        assert vera_del.status_code == 403

        # 5. Add missing FT231XS-R directly to Inventory (with auto-crop) & Add to Project BOM
        missing_comp = analyzed["components"][1]
        inv_resp = await alice_client.post(
            "/api/pcb-inspector/add-to-inventory",
            json={
                "analysis_id": analysis_id,
                "component_id": missing_comp["id"],
                "part_name": missing_comp["part_name"],
                "mpn": missing_comp["mpn"],
                "package": missing_comp["package"],
                "role": missing_comp["role"],
                "image_path": analyzed["image_path"],
                "bbox": missing_comp["bbox"],
                "quantity": 4,
                "storage_location_id": info["bin_id"],
            },
        )
        assert inv_resp.status_code == 201
        created_item_id = inv_resp.json()["item"]["id"]
        assert inv_resp.json()["stock"]["total_quantity"] == 4.0

        bom_resp = await alice_client.post(
            "/api/pcb-inspector/add-to-bom",
            json={
                "project_id": info["project_id"],
                "item_id": created_item_id,
                "designator": "U4",
                "required_quantity": 1,
            },
        )
        assert bom_resp.status_code == 200
        assert bom_resp.json()["item_id"] == created_item_id

        # 6. Export BOM (CSV)
        csv_resp = await vera_client.get(f"/api/pcb-inspector/analyses/{analysis_id}/export-csv")
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        assert "AMS1117-3.3" in csv_resp.text
        assert "FT231XS-R" in csv_resp.text
        assert "Measured 3.302V clean output" in csv_resp.text
    finally:
        await alice_client.aclose()
        await vera_client.aclose()
        await oscar_client.aclose()


@pytest.mark.anyio
async def test_issue46_project_moodboard_uploads_links_gallery_wiki_snapshots_and_rbac(
    sprint3a_env: tuple[Any, dict[str, Any]],
):
    app, info = sprint3a_env
    pid = info["project_id"]
    alice_client = await _login_client(app, "alice")
    bob_client = await _login_client(app, "bob")
    vera_client = await _login_client(app, "vera")
    oscar_client = await _login_client(app, "oscar")

    try:
        # 1. Create an LMWiki note referencing [[project:<id>]] and a linked PcbAnalysis
        factory = get_session_factory()
        async with factory() as session:
            await WikiIndexService.save_page(
                session,
                slug="esp32-gateway-bringup",
                title="ESP32 Gateway Bring-Up Log",
                body=f"# Bring-Up Notes\nLinked to [[project:{pid}]] with 3.3V rail test.",
                page_type="repair_log",
                tags=["esp32", "bringup"],
                owner_user_id=info["alice_id"],
                visibility="public",
            )
            pcb_rec = PcbAnalysis(
                title="Gateway Mainboard Rev A",
                board_revision="Rev A",
                owner_user_id=info["alice_id"],
                project_id=pid,
                components_json=[{"id": "c1", "designator": "U1", "part_name": "ESP32-WROOM-32D"}],
                silkscreen_markers_json=[{"id": "s1", "label": "BOOT", "kind": "pin", "xmin": 0.1, "ymin": 0.1, "xmax": 0.2, "ymax": 0.2}],
                trace_overlays_json=[],
                notes_md="Checked crystal.",
            )
            session.add(pcb_rec)
            await session.commit()

        # 2. Editor (Bob) uploads a PDF schematic, a KiCad schematic, and two Moodboard Gallery snapshots
        pdf_bytes = b"%PDF-1.4\n1 0 obj\n(ESP32_SENSOR_GATEWAY_SCHEMATIC_REVB)\nendobj\n%%EOF"
        up_pdf = await bob_client.post(
            f"/projects/{pid}/assets/upload",
            files={"file": ("gateway_revB.pdf", pdf_bytes, "application/pdf")},
            data={"asset_kind": "schematic", "title": "Gateway Schematic Rev B"},
            follow_redirects=False,
        )
        assert up_pdf.status_code == 303
        assert "saved=asset_uploaded" in up_pdf.headers["location"]

        jpg_bytes = _make_test_jpeg_bytes(800, 600, (32, 64, 128))
        up_gal = await bob_client.post(
            f"/projects/{pid}/assets/upload",
            files={"file": ("prototype_bench.jpg", jpg_bytes, "image/jpeg")},
            data={
                "asset_kind": "gallery",
                "title": "Bench Prototype V1",
                "caption": "Initial OLED + ESP32 breadboard wiring",
            },
            follow_redirects=False,
        )
        assert up_gal.status_code == 303

        # Verify files stored under <data_dir>/projects/<id>/files/ and images/
        proj_dir = info["data_dir"] / "projects" / str(pid)
        assert any((proj_dir / "files").iterdir())
        assert any((proj_dir / "images").iterdir())

        # Verify FTS5 indexing of uploaded PDF schematic
        async with factory() as session:
            fts_hits = await WikiIndexService.search_knowledge(session, "ESP32_SENSOR_GATEWAY_SCHEMATIC_REVB")
            assert any(h.source_type == "project_asset" for h in fts_hits)
            assets = (
                await session.execute(select(ProjectAsset).where(ProjectAsset.project_id == pid))
            ).scalars().all()
            pdf_asset = next(a for a in assets if a.asset_kind == "schematic")
            gal_asset = next(a for a in assets if a.asset_kind == "gallery")

        # 3. Editor adds ordered Reference Links and moves second link to top
        await bob_client.post(
            f"/projects/{pid}/links/add",
            data={
                "title": "Firmware GitHub Repository",
                "url": "https://github.com/mupplelabs/esp32-gateway",
                "category": "repo",
                "description": "Main ESP-IDF firmware",
            },
            follow_redirects=False,
        )
        await bob_client.post(
            f"/projects/{pid}/links/add",
            data={
                "title": "ESP32 Pinout Reference",
                "url": "https://randomnerdtutorials.com/esp32-pinout-reference-gpios/",
                "category": "pinout",
            },
            follow_redirects=False,
        )
        async with factory() as session:
            links_before = await ProjectService.list_links(session, pid)
            assert [l.title for l in links_before] == [
                "Firmware GitHub Repository",
                "ESP32 Pinout Reference",
            ]
            second_link_id = links_before[1].id

        move_resp = await bob_client.post(
            f"/projects/{pid}/links/{second_link_id}/move",
            data={"direction": "up"},
            follow_redirects=False,
        )
        assert move_resp.status_code == 303

        # 4. Update Gallery Caption & Freeze Release Snapshot v0.1
        cap_resp = await bob_client.post(
            f"/projects/{pid}/assets/{gal_asset.id}/caption",
            data={"title": "Bench Prototype V1.1", "caption": "Updated current draw: 48 mA"},
            follow_redirects=False,
        )
        assert cap_resp.status_code == 303

        snap_resp = await bob_client.post(
            f"/projects/{pid}/snapshots",
            data={"version_tag": "v0.1", "notes": "Freeze BOM before JLCPCB order"},
            follow_redirects=False,
        )
        assert snap_resp.status_code == 303

        # 5. Viewer (Vera) can view Workspace tab, see BOM datasheet, Wiki note, PCB session, Lightbox data, and download PDF
        vera_page = await vera_client.get(f"/projects/{pid}?tab=workspace")
        assert vera_page.status_code == 200
        assert 'data-testid="project-moodboard-workspace"' in vera_page.text
        assert "Gateway Schematic Rev B" in vera_page.text
        assert "https://example.org/datasheets/ams1117.pdf" in vera_page.text
        assert "Bench Prototype V1.1" in vera_page.text
        assert "Updated current draw: 48 mA" in vera_page.text
        assert "Gateway Mainboard Rev A" in vera_page.text
        assert "ESP32 Gateway Bring-Up Log" in vera_page.text
        assert "v0.1" in vera_page.text
        # Pinout link was moved above Repo link
        assert vera_page.text.index("ESP32 Pinout Reference") < vera_page.text.index("Firmware GitHub Repository")
        # Viewer does NOT see upload or link creation forms
        assert 'data-testid="project-gallery-upload-form"' not in vera_page.text
        assert 'data-testid="project-file-upload-form"' not in vera_page.text
        assert 'data-testid="project-link-add-form"' not in vera_page.text

        vera_file = await vera_client.get(f"/projects/{pid}/files/{pdf_asset.id}")
        assert vera_file.status_code == 200
        assert vera_file.content == pdf_bytes
        assert "default-src 'none'" in vera_file.headers["content-security-policy"]

        # 6. Viewer & Outsider RBAC enforcement (403 on write for Viewer; 403 on read & write for Outsider)
        vera_upload = await vera_client.post(
            f"/projects/{pid}/assets/upload",
            files={"file": ("hack.pdf", pdf_bytes, "application/pdf")},
            data={"asset_kind": "datasheet"},
        )
        assert vera_upload.status_code == 403

        vera_link = await vera_client.post(
            f"/projects/{pid}/links/add",
            data={"title": "Unauthorized", "url": "https://example.com"},
        )
        assert vera_link.status_code == 403

        vera_snap = await vera_client.post(
            f"/projects/{pid}/snapshots",
            data={"version_tag": "v9.9"},
        )
        assert vera_snap.status_code == 403

        oscar_file = await oscar_client.get(f"/projects/{pid}/files/{pdf_asset.id}")
        assert oscar_file.status_code == 403
        oscar_gal = await oscar_client.get(f"/projects/{pid}/files/{gal_asset.id}")
        assert oscar_gal.status_code == 403

        # 7. Deleting the project cleans up ProjectAsset, ProjectLink, ProjectSnapshot, and disk directory
        del_proj = await alice_client.post(f"/projects/{pid}/delete", follow_redirects=False)
        assert del_proj.status_code == 303
        assert not proj_dir.exists()
        async with factory() as session:
            assert (await session.execute(select(ProjectAsset).where(ProjectAsset.project_id == pid))).scalars().all() == []
            assert (await session.execute(select(ProjectLink).where(ProjectLink.project_id == pid))).scalars().all() == []
            assert (await session.execute(select(ProjectSnapshot).where(ProjectSnapshot.project_id == pid))).scalars().all() == []
    finally:
        await alice_client.aclose()
        await bob_client.aclose()
        await vera_client.aclose()
        await oscar_client.aclose()


@pytest.mark.anyio
async def test_pcb_webcam_base64_offline_silkscreen_pick_by_light_and_svg_csp(
    sprint3a_env: tuple[Any, dict[str, Any]],
):
    import base64

    app, info = sprint3a_env
    pid = info["project_id"]
    alice_client = await _login_client(app, "alice")
    try:
        # 1. Base64 webcam snapshot + offline board preset & custom silkscreen token extraction
        b64_jpg = "data:image/jpeg;base64," + base64.b64encode(_make_test_jpeg_bytes(320, 240)).decode("ascii")
        resp = await alice_client.post(
            "/api/pcb-inspector/analyze",
            json={
                "board_query": "AMS1117-3.3 100nF BOOT EN 3V3 GND TP4 Rev 1.4",
                "image_data_url": b64_jpg,
                "auto_save": True,
            },
        )
        assert resp.status_code == 200
        analysis = resp.json()["analysis"]
        assert analysis["id"] is not None
        assert analysis["board_revision"] == "REV 1.4"
        assert analysis["in_stock_count"] == 2
        silk_labels = {m["label"] for m in analysis["silkscreen_markers"]}
        assert {"BOOT", "EN", "3V3", "GND", "TP4", "REV 1.4"}.issubset(silk_labels)

        # 2. Pick-by-Light trigger for matched component location
        stocked_comp = next(c for c in analysis["components"] if c["in_stock"])
        loc_id = stocked_comp["stock"]["location_id"]
        assert loc_id == info["bin_id"]
        pbl_resp = await alice_client.post(f"/hardware/locations/{loc_id}/illuminate")
        assert pbl_resp.status_code == 200
        assert "results" in pbl_resp.json()

        # 3. Direct live CSV export endpoint
        live_csv = await alice_client.post(
            "/api/pcb-inspector/export-csv",
            json={
                "title": "Custom Power PCB",
                "board_revision": "Rev 1.4",
                "components": analysis["components"],
            },
        )
        assert live_csv.status_code == 200
        assert "AMS1117-3.3" in live_csv.text

        # 4. SVG schematic upload served with strict sandbox Content-Security-Policy
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="80" height="40"/></svg>'
        up_svg = await alice_client.post(
            f"/projects/{pid}/assets/upload",
            files={"file": ("block_diagram.svg", svg_bytes, "image/svg+xml")},
            data={"asset_kind": "schematic", "title": "Block Diagram SVG"},
            follow_redirects=False,
        )
        assert up_svg.status_code == 303
        factory = get_session_factory()
        async with factory() as session:
            assets = await ProjectService.list_assets(session, pid, kind="schematic")
            svg_asset = next(a for a in assets if a.filename.endswith(".svg"))
        svg_get = await alice_client.get(f"/projects/{pid}/files/{svg_asset.id}")
        assert svg_get.status_code == 200
        assert "sandbox;" in svg_get.headers["content-security-policy"]
    finally:
        await alice_client.aclose()


@pytest.mark.anyio
async def test_bento_moodboard_unified_bar_sticky_palette_pins_tags_3d_and_viewer_rbac(
    sprint3a_env: tuple[Any, dict[str, Any]],
):
    import json
    from pathlib import Path

    from app.models import ProjectMoodboardNote

    # 0. Verify EN/DE locale parity for all moodboard keys
    en_proj = json.loads(Path("app/locales/en.json").read_text(encoding="utf-8"))["projects"]
    de_proj = json.loads(Path("app/locales/de.json").read_text(encoding="utf-8"))["projects"]
    moodboard_keys = {k for k in en_proj if k.startswith("moodboard_")}
    assert moodboard_keys.issubset(de_proj.keys())

    app, info = sprint3a_env
    alice_client = await _login_client(app, "alice")
    bob_client = await _login_client(app, "bob")
    vera_client = await _login_client(app, "vera")
    oscar_client = await _login_client(app, "oscar")

    try:
        # 1. Create a fresh public project to verify 0-item Empty State for Editor vs Public Viewer
        create_resp = await alice_client.post(
            "/projects",
            data={"name": "Bento Hardware Deck", "visibility": "public"},
            follow_redirects=False,
        )
        assert create_resp.status_code == 303
        bento_pid = int(create_resp.headers["location"].rstrip("/").split("/")[-1].split("?")[0])
        await alice_client.post(
            f"/projects/{bento_pid}/collaborators",
            data={"username": "bob", "access_level": "editor"},
            follow_redirects=False,
        )
        await alice_client.post(
            f"/projects/{bento_pid}/collaborators",
            data={"username": "vera", "access_level": "viewer"},
            follow_redirects=False,
        )
        await alice_client.post(
            f"/projects/{bento_pid}/visibility",
            data={"visibility": "public"},
            follow_redirects=False,
        )

        # Editor sees unified "+ Add to Moodboard" bar & inviting Empty Dropzone Canvas
        bob_empty = await bob_client.get(f"/projects/{bento_pid}?tab=workspace")
        assert bob_empty.status_code == 200
        assert 'data-testid="moodboard-unified-action-bar"' in bob_empty.text
        assert 'data-testid="moodboard-add-primary-btn"' in bob_empty.text
        assert 'data-testid="moodboard-inline-dropzone"' in bob_empty.text
        assert 'data-testid="moodboard-empty-dropzone"' in bob_empty.text

        # Public non-collaborator (oscar = viewer on public project) sees read-only empty state and NO add bar/dropzone
        oscar_empty = await oscar_client.get(f"/projects/{bento_pid}?tab=workspace")
        assert oscar_empty.status_code == 200
        assert 'data-testid="moodboard-unified-action-bar"' not in oscar_empty.text
        assert 'data-testid="moodboard-add-primary-btn"' not in oscar_empty.text
        assert 'data-testid="moodboard-inline-dropzone"' not in oscar_empty.text
        assert 'data-testid="moodboard-empty-dropzone"' not in oscar_empty.text
        assert 'data-testid="moodboard-empty-readonly"' in oscar_empty.text

        # 2. Editor adds Photo with tags, 3D STEP file, KiCad schematic, Sticky Note, Palette, and tagged Repo link
        jpg_bytes = _make_test_jpeg_bytes(640, 480, (40, 90, 140))
        await bob_client.post(
            f"/projects/{bento_pid}/assets/upload",
            files={"file": ("breadboard_revA.jpg", jpg_bytes, "image/jpeg")},
            data={
                "asset_kind": "gallery",
                "title": "Breadboard Prototype Rev A",
                "caption": "SPI display testing successful!",
                "tags": "#hardware, #esp32 #prototyping",
            },
            follow_redirects=False,
        )
        await bob_client.post(
            f"/projects/{bento_pid}/assets/upload",
            files={"file": ("Enclosure_v1.2.step", b"ISO-10303-21;HEADER;ENDSEC;", "application/octet-stream")},
            data={"asset_kind": "file", "title": "Enclosure_v1.2.step"},
            follow_redirects=False,
        )
        await bob_client.post(
            f"/projects/{bento_pid}/assets/upload",
            files={"file": ("Main_Board.kicad_sch", b"(kicad_sch (version 20230121))", "text/plain")},
            data={"asset_kind": "schematic", "title": "Main_Board.kicad_sch", "tags": "#kicad #circuit", "is_pinned": "1"},
            follow_redirects=False,
        )

        # Workshop Sticky Note & Color/Material Palette
        sticky_resp = await bob_client.post(
            f"/projects/{bento_pid}/moodboard/notes",
            data={
                "note_kind": "sticky_note",
                "title": "REMINDER:",
                "body": "Check LDO thermal dissipation under 5V external load!",
                "tags": "#thermal",
            },
            follow_redirects=False,
        )
        assert sticky_resp.status_code == 303

        palette_resp = await bob_client.post(
            f"/projects/{bento_pid}/moodboard/notes",
            data={
                "note_kind": "palette",
                "title": "Color & Material Palette",
                "body": "Enclosure & LED Theme",
                "swatch_name": ["Matte Charcoal", "Safety Orange", "PCB Green"],
                "swatch_hex": ["#1A1C1E", "#FF6B00", "#0B6623"],
                "tags": "#enclosure",
            },
            follow_redirects=False,
        )
        assert palette_resp.status_code == 303

        await bob_client.post(
            f"/projects/{bento_pid}/links/add",
            data={
                "title": "esp32-bento-firmware",
                "url": "https://github.com/mupplelabs/esp32-bento-firmware",
                "category": "repo",
                "description": "ESP-IDF firmware repository",
                "tags": "#code, #github",
            },
            follow_redirects=False,
        )

        factory = get_session_factory()
        async with factory() as session:
            assets = await ProjectService.list_assets(session, bento_pid)
            photo_asset = next(a for a in assets if a.asset_kind == "gallery")
            notes = await ProjectService.list_moodboard_notes(session, bento_pid)
            sticky_note = next(n for n in notes if n.note_kind == "sticky_note")
            links = await ProjectService.list_links(session, bento_pid)
            repo_link = links[0]

        # Pin photo & sticky note
        assert (await bob_client.post(f"/projects/{bento_pid}/assets/{photo_asset.id}/pin", follow_redirects=False)).status_code == 303
        assert (await bob_client.post(f"/projects/{bento_pid}/moodboard/notes/{sticky_note.id}/pin", follow_redirects=False)).status_code == 303
        assert (await bob_client.post(f"/projects/{bento_pid}/links/{repo_link.id}/pin", follow_redirects=False)).status_code == 303

        # 3. Verify Bento cards, 3D / KiCad badges, Pinned badges, and #tag pills render cleanly
        bob_populated = await bob_client.get(f"/projects/{bento_pid}?tab=workspace")
        assert bob_populated.status_code == 200
        assert 'data-testid="moodboard-bento-grid"' in bob_populated.text
        assert 'data-testid="moodboard-connected-sidebar"' in bob_populated.text
        assert 'data-testid="moodboard-sticky-card"' in bob_populated.text
        assert 'data-testid="moodboard-palette-card"' in bob_populated.text
        assert 'data-testid="moodboard-pinned-badge"' in bob_populated.text
        assert 'data-testid="moodboard-grid-drop-tile"' in bob_populated.text
        assert "#hardware" in bob_populated.text
        assert "#esp32" in bob_populated.text
        assert "#kicad" in bob_populated.text
        assert "#FF6B00" in bob_populated.text
        assert ">3D<" in bob_populated.text
        assert ">KiCad<" in bob_populated.text

        # 4. Viewer & Public Non-Collaborator RBAC: read-only Bento view, no add/drop/pin/delete controls, 403 on all mutations
        for ro_client in (vera_client, oscar_client):
            ro_view = await ro_client.get(f"/projects/{bento_pid}?tab=workspace")
            assert ro_view.status_code == 200
            assert "Breadboard Prototype Rev A" in ro_view.text
            assert "Check LDO thermal dissipation" in ro_view.text
            assert "Color &amp; Material Palette" in ro_view.text or "Color & Material Palette" in ro_view.text
            assert 'data-testid="moodboard-unified-action-bar"' not in ro_view.text
            assert 'data-testid="moodboard-grid-drop-tile"' not in ro_view.text
            assert 'data-testid="moodboard-add-modal"' not in ro_view.text
            assert f"/projects/{bento_pid}/assets/{photo_asset.id}/pin" not in ro_view.text
            assert f"/projects/{bento_pid}/assets/{photo_asset.id}/delete" not in ro_view.text
            assert f"/projects/{bento_pid}/moodboard/notes/{sticky_note.id}/delete" not in ro_view.text

            assert (await ro_client.post(f"/projects/{bento_pid}/assets/{photo_asset.id}/pin")).status_code == 403
            assert (await ro_client.post(f"/projects/{bento_pid}/links/{repo_link.id}/pin")).status_code == 403
            assert (
                await ro_client.post(
                    f"/projects/{bento_pid}/moodboard/notes",
                    data={"note_kind": "sticky_note", "body": "Forbidden"},
                )
            ).status_code == 403
            assert (await ro_client.post(f"/projects/{bento_pid}/moodboard/notes/{sticky_note.id}/pin")).status_code == 403
            assert (await ro_client.post(f"/projects/{bento_pid}/moodboard/notes/{sticky_note.id}/delete")).status_code == 403

        # 5. Editor can delete sticky note, and deleting project cleans up ProjectMoodboardNote rows
        del_note = await bob_client.post(
            f"/projects/{bento_pid}/moodboard/notes/{sticky_note.id}/delete",
            follow_redirects=False,
        )
        assert del_note.status_code == 303
        await alice_client.post(f"/projects/{bento_pid}/delete", follow_redirects=False)
        async with factory() as session:
            remaining = (
                await session.execute(select(ProjectMoodboardNote).where(ProjectMoodboardNote.project_id == bento_pid))
            ).scalars().all()
            assert remaining == []
    finally:
        await alice_client.aclose()
        await bob_client.aclose()
        await vera_client.aclose()
        await oscar_client.aclose()
