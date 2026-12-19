from __future__ import annotations

import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Item,
    ItemStock,
    Project,
    Role,
    StorageLocation,
    SystemSetting,
    User,
    WikiLink,
    WikiPage,
)
from app.services import (
    DASHBOARD_DEFAULT_LAYOUT_KEY,
    AiJobService,
    AuthService,
    CategoryResolverService,
    SettingsService,
    WikiIndexService,
    get_dashboard_widget_loader_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_phase2_wiki_dash.db"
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
        await WikiIndexService.sync_all(session)

    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()


async def test_lmwiki_frontmatter_fts5_backlinks_entity_cards_and_import_export(
    client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    settings = get_settings()

    # 1. Seed a live StorageLocation (with Pick-by-Light mapping), an Item, and a Project
    async with session_factory() as session:
        loc = StorageLocation(
            name="Analog Drawer A1",
            code="BKR:LOC:101",
            hardware_config={"box": 4, "leds": "0,1,2", "color": "#22c55e"},
        )
        session.add(loc)
        await session.flush()

        item = Item(
            plugin_type="electronics",
            code="BKR:ITEM:555",
            name="NE555P Precision Timer",
            unit="pcs",
            min_quantity=5.0,
            attributes={"mpn": "NE555P", "package": "DIP-8"},
        )
        session.add(item)
        await session.flush()

        assert loc.id is not None and item.id is not None
        session.add(
            ItemStock(
                item_id=item.id,
                storage_location_id=loc.id,
                quantity=14.0,
            )
        )

        admin_user = (
            await session.execute(select(User).order_by(User.id.asc()))
        ).scalars().first()
        assert admin_user is not None and admin_user.id is not None
        proj = Project(
            name="Bench Synth Clock",
            description="555 square wave master clock",
            owner_user_id=admin_user.id,
            visibility="public",
        )
        session.add(proj)
        await session.commit()
        await session.refresh(loc)
        await session.refresh(item)
        await session.refresh(proj)
        loc_id, item_id, proj_id = int(loc.id), int(item.id), int(proj.id)

    # 2. Save a wiki note via POST /wiki/save with [[slug]] + [[item:...]] + [[project:...]] + [[loc:...]]
    save_resp = await client.post(
        "/wiki/save",
        data={
            "title": "NE555 Astable Oscillator",
            "slug": "",
            "page_type": "circuit_note",
            "tags": "timer, analog, oscillator",
            "sources": "TI NE555 Datasheet",
            "body": (
                "## Circuit Notes\n\n"
                f"Uses [[item:{item_id}|NE555P Timer]] stored in [[loc:{loc_id}]] "
                f"for project [[project:{proj_id}]].\n\n"
                "See also [[scope-calibration-log]] for waveform verification.\n\n"
                "- [x] Breadboard tested at 1 kHz\n"
                "- [ ] Measure duty cycle jitter\n"
            ),
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303
    assert save_resp.headers["location"] == "/wiki/ne555-astable-oscillator?saved=1"

    md_file = settings.wiki_dir / "ne555-astable-oscillator.md"
    assert md_file.exists()
    disk_content = md_file.read_text(encoding="utf-8")
    assert "id: ne555-astable-oscillator" in disk_content
    assert "type: circuit_note" in disk_content
    assert f"- {item_id}" in disk_content

    # 3. Create target page via .md upload import (with OKF YAML frontmatter) & verify backlinks!
    imported_md = (
        "---\n"
        "id: scope-calibration-log\n"
        "title: Rigol Oscilloscope Calibration Log\n"
        "type: repair_log\n"
        "tags:\n"
        "  - test-gear\n"
        "  - calibration\n"
        "entities:\n"
        f"  items: [{item_id}]\n"
        "sources:\n"
        "  - Service Manual Rev B\n"
        "---\n\n"
        "Verified 1 kHz square wave reference probe compensation.\n"
    )
    imp_resp = await client.post(
        "/wiki/import",
        files=[("files", ("scope_cal.md", imported_md.encode("utf-8"), "text/markdown"))],
        follow_redirects=False,
    )
    assert imp_resp.status_code == 303
    assert imp_resp.headers["location"] == "/wiki/scope-calibration-log?imported=1"

    # Viewing scope-calibration-log must list ne555-astable-oscillator under Backlinks
    cal_view = await client.get("/wiki/scope-calibration-log")
    assert cal_view.status_code == 200
    assert "Rigol Oscilloscope Calibration Log" in cal_view.text
    assert 'data-backlink-slug="ne555-astable-oscillator"' in cal_view.text
    assert "NE555 Astable Oscillator" in cal_view.text

    # Viewing ne555-astable-oscillator renders interactive entity cards + Pick-by-Light button
    note_view = await client.get("/wiki/ne555-astable-oscillator")
    assert note_view.status_code == 200
    nhtml = note_view.text
    assert 'data-testid="wiki-entity-cards"' in nhtml
    assert f'data-item-id="{item_id}"' in nhtml
    assert "14 pcs" in nhtml
    assert f'data-pbl-location-id="{loc_id}"' in nhtml
    assert "Bench Synth Clock" in nhtml

    # 4. 1-Click .md Export preserves OKF YAML frontmatter
    exp_resp = await client.get("/wiki/ne555-astable-oscillator/export")
    assert exp_resp.status_code == 200
    assert 'filename="ne555-astable-oscillator.md"' in exp_resp.headers.get("content-disposition", "")
    assert "id: ne555-astable-oscillator" in exp_resp.text
    assert "TI NE555 Datasheet" in exp_resp.text

    # 5. SQLite FTS5 Search across Wiki notes AND static docs/user_guide_{en,de}.md
    fts_note = await client.get("/wiki?q=Breadboard+oscillator")
    assert fts_note.status_code == 200
    assert 'data-wiki-hit="ne555-astable-oscillator"' in fts_note.text
    assert "<mark>" in fts_note.text

    fts_guide = await client.get("/wiki?q=Pick-by-Light+Customize")
    assert fts_guide.status_code == 200
    assert "user_guide_en" in fts_guide.text

    # Hyphenated / punctuated query must not raise SQLite FTS5 syntax error
    fts_punct = await client.get("/wiki?q=NE555-Astable+[1kHz]:test*")
    assert fts_punct.status_code == 200

    # 6. Disk-as-Single-Source-of-Truth: dropping a new .md file directly into ./data/wiki/ syncs into SQLite
    direct_file = settings.wiki_dir / "bench-psu-repair.md"
    direct_file.write_text(
        "---\ntitle: Bench PSU Ripple Repair\ntype: repair_log\ntags: [psu, recap]\n---\nReplaced C12 bulk capacitor.\n",
        encoding="utf-8",
    )
    sync_view = await client.get("/wiki?q=Ripple+capacitor")
    assert sync_view.status_code == 200
    assert 'data-wiki-hit="bench-psu-repair"' in sync_view.text

    # Deleting the file from disk marks SQLite WikiPage as stale on sync, then cleanup removes it
    direct_file.unlink()
    async with session_factory() as session:
        stats = await WikiIndexService.sync_all(session)
        assert stats["stale_pages"] == 1
        stale_pg = await session.get(WikiPage, "bench-psu-repair")
        assert stale_pg is not None and stale_pg.is_stale is True
        assert await WikiIndexService.cleanup_stale_pages(session) == 1
        assert await session.get(WikiPage, "bench-psu-repair") is None
        links = (
            await session.execute(
                select(WikiLink).where(WikiLink.source_slug == "ne555-astable-oscillator")
            )
        ).scalars().all()
        assert len(links) == 4  # wiki + item + project + location

    # 7. Contextual tabs in Item Detail Drawer and Project Detail + Editor Quick-Inserter API
    drawer_resp = await client.get(f"/items/{item_id}/drawer")
    assert drawer_resp.status_code == 200
    assert 'data-testid="drawer-tab-wiki"' in drawer_resp.text
    assert "NE555 Astable Oscillator" in drawer_resp.text
    assert "Rigol Oscilloscope Calibration Log" in drawer_resp.text

    proj_resp = await client.get(f"/projects/{proj_id}?tab=wiki")
    assert proj_resp.status_code == 200
    assert 'id="project-tab-wiki"' in proj_resp.text
    assert "NE555 Astable Oscillator" in proj_resp.text

    editor_resp = await client.get(f"/wiki/new?item_id={item_id}")
    assert editor_resp.status_code == 200
    assert 'data-testid="wiki-mode-split"' in editor_resp.text
    assert f"[[item:{item_id}|NE555P Precision Timer]]" in editor_resp.text

    ac_resp = await client.get("/api/wiki/entities?kind=item&q=555")
    assert ac_resp.status_code == 200
    assert ac_resp.json()["results"][0]["token"] == f"[[item:{item_id}|NE555P Precision Timer]]"


async def test_customizable_dashboard_presets_persistence_custom_widgets_and_rbac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    custom_widgets_dir = data_dir / "custom_widgets"
    db_path = data_dir / "beaker_dash_local.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    # Create two user custom widgets in ./data/custom_widgets/:
    # 1) bench_env_card (general, item:read) with provider.py + EN/DE locales
    w1_dir = custom_widgets_dir / "bench_env_card"
    (w1_dir / "locales").mkdir(parents=True, exist_ok=True)
    (w1_dir / "widget.yaml").write_text(
        "id: bench_env_card\n"
        "name: Bench Environment\n"
        "name_key: widgets.bench_env_card.name\n"
        "domain: general\n"
        "icon: flask\n"
        "default_visible: true\n"
        "default_span: 1\n"
        "permissions: [item:read]\n",
        encoding="utf-8",
    )
    (w1_dir / "provider.py").write_text(
        "async def get_context(user, context):\n"
        "    return {'bench_temp_c': '22.4 °C', 'viewer': user.username}\n",
        encoding="utf-8",
    )
    (w1_dir / "card.html").write_text(
        '<div class="panel" data-custom-widget="bench_env_card">'
        "<strong>{{ widget_name }}</strong>: <span>{{ bench_temp_c }}</span> ({{ viewer }})"
        "</div>",
        encoding="utf-8",
    )
    (w1_dir / "locales" / "en.json").write_text(
        json.dumps({"widgets": {"bench_env_card": {"name": "Lab Climate Monitor"}}}),
        encoding="utf-8",
    )

    # 2) admin_audit_card (general, requires system:admin)
    w2_dir = custom_widgets_dir / "admin_audit_card"
    w2_dir.mkdir(parents=True, exist_ok=True)
    (w2_dir / "widget.yaml").write_text(
        "id: admin_audit_card\n"
        "name: Admin Audit Telemetry\n"
        "domain: general\n"
        "icon: shield\n"
        "default_visible: true\n"
        "default_span: 2\n"
        "permissions: [system:admin]\n",
        encoding="utf-8",
    )
    (w2_dir / "card.html").write_text(
        '<div class="panel" data-custom-widget="admin_audit_card">SECRET-ADMIN-TELEMETRY</div>',
        encoding="utf-8",
    )

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "labadmin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "AdminPass!2026")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_startup(session)
        await CategoryResolverService.seed_all_plugins(session)
        member_role = (
            await session.execute(select(Role).where(Role.name == "member"))
        ).scalar_one()
        assert member_role.id is not None
        await AuthService.create_user(
            session,
            username="alice",
            display_name="Alice Maker",
            password="AlicePassword!123",
            role_id=member_role.id,
        )

    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()
    app = create_app()

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # Sign in as member 'alice'
            login_alice = await ac.post(
                "/auth/login",
                data={"username": "alice", "password": "AlicePassword!123"},
                follow_redirects=False,
            )
            assert login_alice.status_code == 303

            # 1. Default Workshop Daily grid on GET /:
            #    Locked normal grid shows quick_actions, restock_alerts, recent_stock, kpi_telemetry, and bench_env_card,
            #    hides quick_capture & pinned_tools by default, and enforces RBAC by hiding admin_audit_card!
            dash = await ac.get("/")
            assert dash.status_code == 200
            dhtml = dash.text
            assert 'data-testid="dashboard-widget-grid"' in dhtml
            assert 'data-locked="true"' in dhtml
            assert 'data-widget-id="quick_actions"' in dhtml
            assert 'data-widget-id="restock_alerts"' in dhtml
            assert 'data-widget-id="recent_stock"' in dhtml
            assert 'data-widget-id="kpi_telemetry"' in dhtml
            assert 'data-custom-widget="bench_env_card"' in dhtml
            assert "Lab Climate Monitor" in dhtml
            assert "22.4 °C" in dhtml
            assert 'data-widget-id="quick_capture"' not in dhtml
            assert 'data-widget-id="pinned_tools"' not in dhtml
            assert "SECRET-ADMIN-TELEMETRY" not in dhtml

            # Direct widget endpoint enforces RBAC (403 for member on system:admin widget)
            forbidden_w = await ac.get("/api/widgets/general/admin_audit_card")
            assert forbidden_w.status_code == 403
            ok_w = await ac.get("/api/widgets/general/bench_env_card")
            assert ok_w.status_code == 200
            assert "Lab Climate Monitor" in ok_w.text

            # 2. Customize layout for Alice: enable quick_capture, pinned_tools, electronics_stock_pulse & fasteners_fill_watch,
            #    reorder kpi_telemetry first, and save to User.dashboard_layout
            save_alice = await ac.post(
                "/api/dashboard/layout",
                json={
                    "preset": "custom",
                    "pinned_tool_ids": ["resistor_decoder"],
                    "widgets": [
                        {"id": "kpi_telemetry", "visible": True, "span": "full"},
                        {"id": "quick_capture", "visible": True, "span": "half"},
                        {"id": "pinned_tools", "visible": True, "span": "half"},
                        {"id": "electronics_stock_pulse", "visible": True, "span": "half"},
                        {"id": "fasteners_fill_watch", "visible": True, "span": "half"},
                        {"id": "quick_actions", "visible": False, "span": "full"},
                        {"id": "restock_alerts", "visible": False, "span": "half"},
                        {"id": "recent_stock", "visible": True, "span": "full"},
                    ],
                },
            )
            assert save_alice.status_code == 200

            dash_alice = (await ac.get("/")).text
            assert 'data-widget-id="quick_capture"' in dash_alice
            assert 'class="capture-step1-card"' in dash_alice
            assert 'data-widget-id="pinned_tools"' in dash_alice
            assert 'data-pinned-tool="resistor_decoder"' in dash_alice
            assert 'data-plugin-widget="electronics_stock_pulse"' in dash_alice
            assert 'data-plugin-widget="fasteners_fill_watch"' in dash_alice
            assert dash_alice.index('data-widget-id="kpi_telemetry"') < dash_alice.index(
                'data-widget-id="quick_capture"'
            )

            # 3. Disabling 'fasteners' plugin in SettingsService automatically hides fasteners_fill_watch!
            async with session_factory() as session:
                await SettingsService.set_plugin_enabled(session, domain="fasteners", enabled=False)

            dash_no_fasteners = (await ac.get("/")).text
            assert 'data-plugin-widget="fasteners_fill_watch"' not in dash_no_fasteners
            disabled_ep = await ac.get("/api/widgets/fasteners/fasteners_fill_watch")
            assert disabled_ep.status_code == 404

            # 4. Sign in as labadmin: isolated from Alice's layout, sees admin_audit_card, and can set SystemSetting fallback!
            await ac.post("/auth/logout")
            login_admin = await ac.post(
                "/auth/login",
                data={"username": "labadmin", "password": "AdminPass!2026"},
                follow_redirects=False,
            )
            assert login_admin.status_code == 303

            dash_admin = (await ac.get("/")).text
            assert "SECRET-ADMIN-TELEMETRY" in dash_admin
            assert 'data-widget-id="quick_capture"' not in dash_admin

            # Apply Intake / Kiosk preset & save global fallback in SystemSetting
            preset_resp = await ac.post(
                "/dashboard/layout/preset",
                data={"preset": "intake_kiosk", "save_as_global_default": "1"},
                follow_redirects=False,
            )
            assert preset_resp.status_code == 303
            dash_intake = (await ac.get("/")).text
            assert 'data-widget-id="quick_capture"' in dash_intake

            async with session_factory() as session:
                sys_setting = await session.get(SystemSetting, DASHBOARD_DEFAULT_LAYOUT_KEY)
                assert sys_setting is not None
                assert sys_setting.value_json["preset"] == "intake_kiosk"

                # Create a new member 'bob' with no User.dashboard_layout -> must fall back to SystemSetting!
                member_role = (
                    await session.execute(select(Role).where(Role.name == "member"))
                ).scalar_one()
                assert member_role.id is not None
                await AuthService.create_user(
                    session,
                    username="bob",
                    display_name="Bob Newbie",
                    password="BobPassword!123",
                    role_id=member_role.id,
                )

            await ac.post("/auth/logout")
            await ac.post(
                "/auth/login",
                data={"username": "bob", "password": "BobPassword!123"},
                follow_redirects=False,
            )
            dash_bob = (await ac.get("/")).text
            assert 'data-widget-id="quick_capture"' in dash_bob
    finally:
        await AiJobService.clear_all_jobs()
        await dispose_engine()
        get_settings.cache_clear()
        get_plugin_loader_service().reload_plugins()
        get_tool_loader_service().reload_tools()
        get_dashboard_widget_loader_service().reload_widgets()
        get_i18n_service().reload()


async def test_calm_dashboard_ux_icon_drawer_five_row_cap_and_no_redundant_search(
    client: AsyncClient,
) -> None:
    """
    Calm Dashboard UI/UX checks:
    1. Compact icon-only trigger (w-9 h-9, border-faint, title/aria-label) + slim right Slide-Over-Drawer.
    2. restock_alerts & recent_stock default to half-width ('half') side-by-side in Workshop Daily,
       capped at max 5 rows each with a calm 'View all →' / 'Alle anzeigen →' footer link.
    3. Redundant internal search bar (#dashboard-filter-q) inside recent_stock is removed.
    """
    loc_resp = await client.post("/api/locations", json={"name": "Calm Rack A1"})
    assert loc_resp.status_code == 201
    loc_id = loc_resp.json()["id"]

    # Seed 8 low-stock items so both restock_alerts and recent_stock have > 5 candidates
    for i in range(8):
        item_resp = await client.post(
            "/api/items",
            json={
                "name": f"Calm Resistor R{i + 1}",
                "min_quantity": 10,
                "unit": "pcs",
                "initial_quantity": 2,
                "initial_location_id": loc_id,
                "attributes": {"item_type": "electronics", "class": "resistor", "value": f"{i + 1}k"},
            },
        )
        assert item_resp.status_code == 201

    # Switch to German locale via /lang/de to verify 'Dashboard anpassen' and 'Alle anzeigen →'
    lang_switch = await client.get("/lang/de?next=/", follow_redirects=False)
    assert lang_switch.status_code in (302, 303)
    dash_de_resp = await client.get("/")
    assert dash_de_resp.status_code == 200
    dhtml = dash_de_resp.text

    # 1. Compact icon-only trigger + Slide-Over-Drawer (not inline block)
    main_html = dhtml[dhtml.index('<main id="main-content"') : dhtml.index("</main>")]
    assert 'id="dashboard-customize-toggle-btn"' in main_html
    assert 'class="dash-customize-trigger w-9 h-9"' in main_html
    assert 'title="Dashboard anpassen"' in main_html
    assert 'aria-label="Dashboard anpassen"' in main_html
    assert "Anpassung schließen" not in main_html
    assert "Close Customizer" not in main_html
    assert 'class="slide-drawer dash-customize-drawer"' in main_html

    # 2. Workshop Daily defaults restock_alerts & recent_stock to half-width side-by-side
    assert 'data-widget-id="restock_alerts"\n        data-widget-span="half"' in dhtml
    assert 'data-widget-id="recent_stock"\n        data-widget-span="half"' in dhtml

    # Capped at max 5 entries per list card + calm footer links + no table headers/thumbs/bin-chips in recent_stock
    assert main_html.count("data-restock-item-id=") == 5
    assert main_html.count('id="dash-item-row-') == 5
    assert 'data-testid="recent-stock-calm-list"' in main_html
    assert "item-thumb-box" not in main_html
    assert "bin-chip" not in main_html
    assert "Bauteil / Wert" not in main_html
    assert 'data-testid="restock-view-all-link"' in main_html
    assert 'data-testid="recent-stock-view-all-link"' in main_html
    assert main_html.count("Alle anzeigen →") >= 2

    # 3. All redundant search fields removed from dashboard widgets (Omni-Search in topbar handles search)
    assert 'id="dashboard-filter-q"' not in main_html
    assert 'id="dashboard-quick-search-q"' not in main_html
    assert 'id="dashboard-quick-scan-qr-btn"' in main_html

