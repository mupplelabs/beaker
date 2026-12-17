"""Sprint 3D tests: Issue #29 (Kiosk RFID/NFC badge login, enrollment & optional OIDC) and Issue #16 (BOM Import & KiCad v8/v9 HTTP Library API).

All HTTP calls for OIDC are mocked via ``httpx.MockTransport`` — 100% offline.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import zipfile

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, ProjectBomItem, RestockStatus, Role, TransactionReason, User
from app.services import (
    AuthService,
    BomImportService,
    CategoryResolverService,
    InventoryService,
    ProjectService,
    SECRET_MASK,
    SettingsService,
    set_oidc_transport_override,
)


@pytest.fixture(autouse=True)
def _reset_state():
    AuthService.reset_rate_limits()
    BomImportService.clear_staged_cache()
    set_oidc_transport_override(None)
    yield
    AuthService.reset_rate_limits()
    BomImportService.clear_staged_cache()
    set_oidc_transport_override(None)


async def _setup_test_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    extra_env: dict[str, str] | None = None,
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_sprint3d.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("SECRET_KEY", "sprint3d-test-secret-key")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("KIOSK_AUTO_LOGOUT_SECONDS", "60")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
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

    app = create_app()
    return app, factory, data_dir


def _build_minimal_xlsx(rows: list[list[str | int | float]]) -> bytes:
    """Create a valid dependency-free OOXML .xlsx workbook in memory for testing."""
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def _col_letter(col_i: int) -> str:
        out = ""
        n = col_i + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out = chr(ord("A") + rem) + out
        return out

    sheet_rows_xml: list[str] = []
    for r_i, row in enumerate(rows, start=1):
        cells_xml: list[str] = []
        for c_i, val in enumerate(row):
            if val is None or val == "":
                continue
            ref = f"{_col_letter(c_i)}{r_i}"
            if isinstance(val, (int, float)):
                cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
            else:
                s = str(val)
                if s not in shared_idx:
                    shared_idx[s] = len(shared)
                    shared.append(s)
                cells_xml.append(f'<c r="{ref}" t="s"><v>{shared_idx[s]}</v></c>')
        sheet_rows_xml.append(f'<row r="{r_i}">{"".join(cells_xml)}</row>')

    ss_items = "".join(
        f"<si><t>{s.replace('&', '&amp;').replace('<', '&lt;')}</t></si>" for s in shared
    )
    ss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(shared)}" uniqueCount="{len(shared)}">'
        f"{ss_items}</sst>"
    )
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
        "</worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="BOM" sheetId="1" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>'
        "</workbook>"
    )
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        "</Types>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/sharedStrings.xml", ss_xml)
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)
    return buf.getvalue()


def _encode_mock_jwt(claims: dict[str, object]) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.mock_signature"


# -----------------------------------------------------------------------------
# 1. Issue #29 — Kiosk RFID/NFC Badge Login, Unique Validation & PIN Fallback
# -----------------------------------------------------------------------------


async def test_kiosk_rfid_login_enrollment_uniqueness_and_pin_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="local")
    try:
        async with factory() as session:
            roles = await AuthService.ensure_default_roles(session)
            member_role = roles["member"]
            assert member_role.id is not None

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # Sign in as admin to enroll users & test /admin + /profile RFID management
            login_res = await client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "adminpass123"},
            )
            assert login_res.status_code == 200

            # Admin links own RFID badge via /profile/rfid (normalizes colons & lowercase)
            prof_rfid = await client.post(
                "/profile/rfid",
                data={"rfid_uid": "04:a2:9f:11:cc"},
                headers={"HX-Request": "true"},
            )
            assert prof_rfid.status_code == 200
            assert "04A29F11CC" in prof_rfid.text

            # Create member via /api/admin/users with PIN + unique RFID badge
            create_member = await client.post(
                "/api/admin/users",
                json={
                    "username": "nina_nfc",
                    "display_name": "Nina NFC",
                    "role_id": member_role.id,
                    "password": "memberpassword",
                    "kiosk_pin": "4826",
                    "rfid_uid": "dead-beef-42",
                },
            )
            assert create_member.status_code == 201
            member_data = create_member.json()
            assert member_data["rfid_uid"] == "DEADBEEF42"
            assert member_data["has_rfid_badge"] is True

            # Duplicate RFID UID check (even formatted differently!) must fail with 400
            dup_res = await client.post(
                "/api/admin/users",
                json={
                    "username": "bob_dup",
                    "display_name": "Bob",
                    "role_id": member_role.id,
                    "rfid_uid": "04-a2-9f-11-cc",
                },
            )
            assert dup_res.status_code == 400
            assert "already linked" in dup_res.json()["detail"].lower()

            # Admin removes own badge on /profile/rfid/delete
            del_prof = await client.post("/profile/rfid/delete", headers={"HX-Request": "true"})
            assert del_prof.status_code == 200
            assert "Not enrolled" in del_prof.text

            await client.post("/api/auth/logout")

            # Default KIOSK_RFID_ENABLED is false: UI hides RFID boxes and /api/auth/rfid returns 403
            login_default = await client.get("/login")
            assert login_default.status_code == 200
            assert 'data-testid="inline-rfid-box"' not in login_default.text
            assert 'data-testid="modal-rfid-box"' not in login_default.text

            rfid_disabled = await client.post(
                "/api/auth/rfid",
                json={"rfid_uid": "DEADBEEF42"},
                headers={"X-Terminal-ID": "bench-kiosk-1"},
            )
            assert rfid_disabled.status_code == 403
            assert rfid_disabled.json()["fallback_to_pin"] is True

            # Admin enables Kiosk RFID login via /admin/settings/kiosk
            await client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "adminpass123"},
            )
            enable_rfid = await client.post(
                "/admin/settings/kiosk",
                data={
                    "label_default_format": "62x29mm",
                    "kiosk_default_locale": "en",
                    "kiosk_auto_logout_seconds": "60",
                    "kiosk_rfid_enabled_present": "1",
                    "kiosk_rfid_enabled": "true",
                    "auth_allow_guest_present": "1",
                    "auth_allow_guest": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert enable_rfid.status_code == 200
            await client.post("/api/auth/logout")

            login_enabled = await client.get("/login")
            assert 'data-testid="inline-rfid-box"' in login_enabled.text
            assert 'data-testid="modal-rfid-box"' in login_enabled.text

            # Kiosk RFID badge login works with raw wedge hex / separators once enabled
            rfid_ok = await client.post(
                "/api/auth/rfid",
                json={"rfid_uid": "de:ad:be:ef:42"},
                headers={"X-Terminal-ID": "bench-kiosk-1"},
            )
            assert rfid_ok.status_code == 200
            rfid_payload = rfid_ok.json()
            assert rfid_payload["ok"] is True
            assert rfid_payload["username"] == "nina_nfc"
            assert rfid_payload["auth_method"] == "rfid"

            me_res = (await client.get("/api/auth/me")).json()
            assert me_res["is_authenticated"] is True
            assert me_res["auth_method"] == "rfid"
            assert me_res["kiosk_session"] is True

            # Non-admin member cannot mutate RFID UID on /profile/rfid (403 Forbidden)
            forbidden_rfid = await client.post(
                "/profile/rfid",
                data={"rfid_uid": "11223344"},
            )
            assert forbidden_rfid.status_code == 403

            await client.post("/api/auth/logout")

            # Rate limiting: 5 bad badge scans on terminal -> 6th returns 429 with fallback_to_pin
            for attempt in range(5):
                bad = await client.post(
                    "/api/auth/rfid",
                    json={"rfid_uid": f"BADBAD0{attempt}"},
                    headers={"X-Terminal-ID": "bench-kiosk-2"},
                )
                assert bad.status_code == 401
                assert bad.json()["fallback_to_pin"] is True

            limited = await client.post(
                "/api/auth/rfid",
                json={"rfid_uid": "DEADBEEF42"},
                headers={"X-Terminal-ID": "bench-kiosk-2"},
            )
            assert limited.status_code == 429
            assert limited.json()["fallback_to_pin"] is True
            assert int(limited.headers["Retry-After"]) >= 1

            # Automatic PIN-pad fallback STILL works immediately on the same terminal!
            pin_fallback = await client.post(
                "/api/auth/pin",
                json={"pin": "4826"},
                headers={"X-Terminal-ID": "bench-kiosk-2"},
            )
            assert pin_fallback.status_code == 200
            assert pin_fallback.json()["username"] == "nina_nfc"
            assert pin_fallback.json()["auth_method"] == "pin"
    finally:
        await dispose_engine()


# -----------------------------------------------------------------------------
# 2. Issue #29 — Optional AUTH_MODE=oidc (Mocked IdP + JIT Provisioning + Role Map)
# -----------------------------------------------------------------------------


async def test_oidc_login_callback_jit_provisioning_and_role_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role_map = json.dumps(
        {
            "makerspace-admins": "admin",
            "electronics-leads": "maintainer",
            "workshop-members": "member",
        }
    )
    app, factory, _ = await _setup_test_app(
        tmp_path,
        monkeypatch,
        auth_mode="oidc",
        extra_env={
            "OIDC_ISSUER_URL": "https://idp.makerspace.test/application/o/beaker",
            "OIDC_CLIENT_ID": "beaker-client",
            "OIDC_CLIENT_SECRET": "beaker-super-secret",
            "OIDC_SCOPES": "openid profile email groups",
            "OIDC_ROLE_CLAIM": "realm_access.roles",
            "OIDC_ROLE_MAP_JSON": role_map,
        },
    )

    current_idp_groups: list[str] = ["workshop-members", "electronics-leads"]
    observed_token_forms: list[dict[str, list[str]]] = []

    def _mock_idp(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": "https://idp.makerspace.test/application/o/beaker",
                    "authorization_endpoint": "https://idp.makerspace.test/authorize",
                    "token_endpoint": "https://idp.makerspace.test/token",
                    "userinfo_endpoint": "https://idp.makerspace.test/userinfo",
                },
            )
        if request.url.path == "/token" and request.method == "POST":
            form = parse_qs(request.content.decode("utf-8"))
            observed_token_forms.append(form)
            assert form["client_id"] == ["beaker-client"]
            assert form["client_secret"] == ["beaker-super-secret"]
            assert "code_verifier" in form
            id_tok = _encode_mock_jwt(
                {
                    "sub": "oidc-user-sub-9001",
                    "preferred_username": "clara_circuit",
                    "email": "clara@makerspace.test",
                }
            )
            return httpx.Response(
                200,
                json={
                    "access_token": "mock-access-token-xyz",
                    "token_type": "Bearer",
                    "id_token": id_tok,
                },
            )
        if request.url.path == "/userinfo":
            assert request.headers.get("Authorization") == "Bearer mock-access-token-xyz"
            return httpx.Response(
                200,
                json={
                    "sub": "oidc-user-sub-9001",
                    "name": "Clara Circuit",
                    "email": "clara@makerspace.test",
                    "realm_access": {"roles": list(current_idp_groups)},
                },
            )
        return httpx.Response(404)

    set_oidc_transport_override(httpx.MockTransport(_mock_idp))

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # /login renders the OIDC Single Sign-On CTA
            login_html = await client.get("/login")
            assert login_html.status_code == 200
            assert 'data-testid="oidc-login-btn"' in login_html.text

            # Step 1: Start OIDC flow
            start = await client.get("/auth/oidc/login?next=/projects", follow_redirects=False)
            assert start.status_code == 302
            loc = start.headers["location"]
            parsed = urlparse(loc)
            assert parsed.netloc == "idp.makerspace.test"
            qs = parse_qs(parsed.query)
            assert qs["client_id"] == ["beaker-client"]
            assert qs["code_challenge_method"] == ["S256"]
            oidc_state = qs["state"][0]

            # Tampered state must be rejected cleanly
            bad_cb = await client.get(
                "/auth/oidc/callback?code=auth-code-1&state=wrong-state",
                follow_redirects=False,
            )
            assert bad_cb.status_code == 303
            assert "oidc_error=" in bad_cb.headers["location"]

            # Re-initiate clean state cookie and complete callback
            start2 = await client.get("/auth/oidc/login?next=/projects", follow_redirects=False)
            oidc_state2 = parse_qs(urlparse(start2.headers["location"]).query)["state"][0]

            cb = await client.get(
                f"/auth/oidc/callback?code=valid-code-123&state={oidc_state2}",
                follow_redirects=False,
            )
            assert cb.status_code == 303
            assert cb.headers["location"] == "/projects"
            assert len(observed_token_forms) == 1

            # Verify JIT user creation & highest-privilege group role mapping (maintainer > member)
            me = (await client.get("/api/auth/me")).json()
            assert me["is_authenticated"] is True
            assert me["auth_method"] == "oidc"
            assert me["user"]["username"] == "clara_circuit"
            assert me["user"]["display_name"] == "Clara Circuit"
            assert me["user"]["role"] == "maintainer"

            # Promote Clara in IdP groups -> next OIDC login updates her role to admin
            current_idp_groups[:] = ["makerspace-admins"]
            start3 = await client.get("/auth/oidc/login?next=/admin", follow_redirects=False)
            state3 = parse_qs(urlparse(start3.headers["location"]).query)["state"][0]
            cb3 = await client.get(
                f"/auth/oidc/callback?code=valid-code-456&state={state3}",
                follow_redirects=False,
            )
            assert cb3.status_code == 303
            me_admin = (await client.get("/api/auth/me")).json()
            assert me_admin["user"]["role"] == "admin"

            # Verify OIDC secret masking round-trip via /api/admin/settings/oidc
            oidc_api = (await client.get("/api/admin/settings/oidc")).json()
            assert oidc_api["client_secret"] == SECRET_MASK
            upd_oidc = await client.post(
                "/api/admin/settings/oidc",
                json={
                    "issuer_url": oidc_api["issuer_url"],
                    "client_id": oidc_api["client_id"],
                    "client_secret": SECRET_MASK,
                    "scopes": "openid profile email",
                    "role_claim": "realm_access.roles",
                    "role_map_json": role_map,
                },
            )
            assert upd_oidc.status_code == 200
            async with factory() as session:
                eff_oidc = await SettingsService.get_effective_oidc_config(session)
                assert eff_oidc.client_secret == "beaker-super-secret"

            # Also verify Kiosk RFID badge login works in AUTH_MODE=oidc once enabled!
            async with factory() as session:
                clara = (
                    await session.execute(select(User).where(User.username == "clara_circuit"))
                ).scalar_one()
                await AuthService.update_user(session, clara.id, new_rfid_uid="CAFEBABE99")
                await SettingsService.update_many(session, {"kiosk.rfid_enabled": True}, user_id=clara.id)

            await client.post("/api/auth/logout")
            rfid_in_oidc = await client.post("/api/auth/rfid", json={"rfid_uid": "CAFEBABE99"})
            assert rfid_in_oidc.status_code == 200
            assert rfid_in_oidc.json()["username"] == "clara_circuit"
    finally:
        await dispose_engine()


# -----------------------------------------------------------------------------
# 3. Issue #16 — Multi-Format BOM Import (KiCad XML/Netlist/CSV, EasyEDA, XLSX)
# -----------------------------------------------------------------------------


async def test_bom_import_formats_availability_matching_and_restock_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with factory() as session:
            sys_ctx = await AuthService.resolve_current_user(session)
            bin_a = await InventoryService.create_location(session, name="SMD Organizer A1")
            assert bin_a.id is not None

            # 1) Available item (matched by MPN, stock 25 >= 3)
            res_10k = await InventoryService.create_item(
                session,
                name="10k 0603 SMD Resistor 1%",
                user_id=sys_ctx.id,
                plugin_type="electronics",
                attributes={
                    "component_class": "resistor",
                    "mpn": "RC0603FR-0710KL",
                    "manufacturer": "Yageo",
                    "value": "10k",
                    "footprint": "Resistor_SMD:R_0603_1608Metric",
                },
            )
            await InventoryService.adjust_stock(
                session,
                item_id=int(res_10k.id),
                storage_location_id=bin_a.id,
                user_id=sys_ctx.id,
                delta=25,
                reason=TransactionReason.INVENTORY,
            )

            # 2) Partial item (matched by MPN/name, stock 1 < 4)
            timer_555 = await InventoryService.create_item(
                session,
                name="NE555P Precision Timer",
                user_id=sys_ctx.id,
                plugin_type="electronics",
                attributes={
                    "component_class": "ic",
                    "mpn": "NE555P",
                    "manufacturer": "Texas Instruments",
                    "footprint": "Package_DIP:DIP-8_W7.62mm",
                },
            )
            await InventoryService.adjust_stock(
                session,
                item_id=int(timer_555.id),
                storage_location_id=bin_a.id,
                user_id=sys_ctx.id,
                delta=1,
                reason=TransactionReason.INVENTORY,
            )

            # 3) Zero-stock item matched by Value + Footprint (100nF + 0603, stock 0)
            cap_100n = await InventoryService.create_item(
                session,
                name="100nF X7R Ceramic Capacitor",
                user_id=sys_ctx.id,
                plugin_type="electronics",
                attributes={
                    "component_class": "capacitor",
                    "value": "100nF",
                    "footprint": "Capacitor_SMD:C_0603_1608Metric",
                },
            )
            assert cap_100n.id is not None

            proj = await ProjectService.create_project(
                session,
                name="Synth Filter Board",
                owner_user_id=sys_ctx.id,
            )
            assert proj.id is not None
            proj_id = int(proj.id)

        # Verify unit parsers for KiCad XML, KiCad Netlist (.net), EasyEDA UTF-16 TSV, and XLSX
        kicad_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <export version="E">
          <components>
            <comp ref="R1">
              <value>10k</value>
              <footprint>Resistor_SMD:R_0603_1608Metric</footprint>
              <fields><field name="MPN">RC0603FR-0710KL</field></fields>
            </comp>
            <comp ref="R2">
              <value>10k</value>
              <footprint>Resistor_SMD:R_0603_1608Metric</footprint>
              <fields><field name="MPN">RC0603FR-0710KL</field></fields>
            </comp>
            <comp ref="R99">
              <value>0R</value>
              <footprint>Resistor_SMD:R_0603_1608Metric</footprint>
              <property name="dnp" value="1"/>
            </comp>
          </components>
        </export>"""
        fmt_xml, _, rows_xml = BomImportService.parse_bom_bytes("board.xml", kicad_xml)
        assert fmt_xml == "kicad_xml"
        assert rows_xml[0]["Reference"] == "R1, R2"
        assert rows_xml[0]["Quantity"] == "2"

        kicad_net = b"""(export (version "E")
          (components
            (comp (ref "U1") (value "NE555P") (footprint "Package_DIP:DIP-8_W7.62mm")
              (fields (field (name "MPN") "NE555P")))
            (comp (ref "C1") (value "100nF") (footprint "Capacitor_SMD:C_0603_1608Metric"))
          )
        )"""
        fmt_net, _, rows_net = BomImportService.parse_bom_bytes("board.net", kicad_net)
        assert fmt_net == "kicad_netlist"
        assert len(rows_net) == 2

        easyeda_tsv = (
            "Designator\tComment\tFootprint\tQuantity\tManufacturer Part\tLCSC Part\n"
            "R1,R2,R3\t10k\t0603\t3\tRC0603FR-0710KL\tC25804\n"
            "U1,U2,U3,U4\tNE555P\tDIP-8\t4\tNE555P\tC7593\n"
            "C1,C2\t100nF\tC0603\t2\t\t\n"
            "U9\tSTM32G031F8P6\tTSSOP-20\t2\tSTM32G031F8P6\tC529332\n"
        ).encode("utf-16")
        fmt_easy, _, rows_easy = BomImportService.parse_bom_bytes("easyeda_bom.tsv", easyeda_tsv)
        assert fmt_easy == "easyeda_csv"
        assert len(rows_easy) == 4

        xlsx_bytes = _build_minimal_xlsx(
            [
                ["RefDes", "PartVal", "Pkg", "NeedQty", "MfgPN"],
                ["R1, R2, R3", "10k", "R_0603_1608Metric", 3, "RC0603FR-0710KL"],
                ["U1, U2, U3, U4", "NE555P", "DIP-8", 4, "NE555P"],
                ["C1, C2", "100nF", "C_0603_1608Metric", 2, ""],
                ["U9, U10", "STM32G031F8P6", "TSSOP-20", 2, "STM32G031F8P6"],
            ]
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # Upload XLSX with custom column names, then verify manual column remap + traffic lights
            prev_res = await client.post(
                f"/projects/{proj_id}/bom/import/preview",
                files={"file": ("synth_bom.xlsx", xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                headers={"HX-Request": "true"},
            )
            assert prev_res.status_code == 200
            assert 'data-testid="bom-import-preview-card"' in prev_res.text
            assert ">xlsx<" in prev_res.text

            # Extract staging token from hidden input
            import re

            m_tok = re.search(r'name="token"\s+value="([a-f0-9]+)"', prev_res.text)
            assert m_tok is not None
            stage_token = m_tok.group(1)

            # Remap custom columns explicitly (`PartVal` -> value, `Pkg` -> footprint, `NeedQty` -> quantity, `MfgPN` -> mpn)
            remap_res = await client.post(
                f"/projects/{proj_id}/bom/import/remap",
                data={
                    "token": stage_token,
                    "map__RefDes": "reference",
                    "map__PartVal": "value",
                    "map__Pkg": "footprint",
                    "map__NeedQty": "quantity",
                    "map__MfgPN": "mpn",
                },
                headers={"HX-Request": "true"},
            )
            assert remap_res.status_code == 200
            # Traffic lights: 1 ok (10k), 1 partial (NE555P), 2 missing (100nF 0-stock + STM32 unmatched)
            assert "In stock: 1" in remap_res.text
            assert "Partial: 1" in remap_res.text
            assert "Not in stock: 2" in remap_res.text

            # Confirm 1-click import to BOM + create missing items + flag shortages on Restock List
            confirm_res = await client.post(
                f"/projects/{proj_id}/bom/import/confirm",
                data={
                    "token": stage_token,
                    "map__RefDes": "reference",
                    "map__PartVal": "value",
                    "map__Pkg": "footprint",
                    "map__NeedQty": "quantity",
                    "map__MfgPN": "mpn",
                    "action_mode": "import_bom",
                    "create_missing_items": "1",
                    "flag_shortages_on_restock": "1",
                },
                follow_redirects=False,
            )
            assert confirm_res.status_code == 303
            assert "saved=bom_imported" in confirm_res.headers["location"]
            assert "flagged=3" in confirm_res.headers["location"]

            # Also verify 1-click "push_missing_restock" action directly from a KiCad CSV upload
            kicad_csv = (
                b"Reference,Value,Footprint,Qty,MPN\n"
                b"U20,LM358DR,Package_SO:SOIC-8,5,LM358DR\n"
            )
            prev_csv = await client.post(
                f"/projects/{proj_id}/bom/import/preview",
                files={"file": ("amp.csv", kicad_csv, "text/csv")},
                headers={"HX-Request": "true"},
            )
            assert prev_csv.status_code == 200
            tok_csv = re.search(r'name="token"\s+value="([a-f0-9]+)"', prev_csv.text)
            assert tok_csv is not None
            push_res = await client.post(
                f"/projects/{proj_id}/bom/import/confirm",
                data={
                    "token": tok_csv.group(1),
                    "action_mode": "push_missing_restock",
                },
                follow_redirects=False,
            )
            assert push_res.status_code == 303
            assert "flagged=1" in push_res.headers["location"]

        async with factory() as session:
            bom_rows = (
                await session.execute(select(ProjectBomItem).where(ProjectBomItem.project_id == proj_id))
            ).scalars().all()
            assert len(bom_rows) == 5

            stm_item = (
                await session.execute(select(Item).where(Item.name.contains("STM32G031F8P6")))
            ).scalar_one_or_none()
            assert stm_item is not None
            assert stm_item.restock_status == RestockStatus.NEEDED
            assert (stm_item.attributes or {}).get("mpn") == "STM32G031F8P6"

            lm358_item = (
                await session.execute(select(Item).where(Item.name.contains("LM358DR")))
            ).scalar_one_or_none()
            assert lm358_item is not None
            assert lm358_item.restock_status == RestockStatus.NEEDED
            assert lm358_item.min_quantity == 5.0
    finally:
        await dispose_engine()


# -----------------------------------------------------------------------------
# 4. Issue #16 — KiCad v8/v9 HTTP Library API & .kicad_httplib Token Security
# -----------------------------------------------------------------------------


async def test_kicad_http_library_v1_schema_and_token_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, factory, _ = await _setup_test_app(tmp_path, monkeypatch, auth_mode="local")
    try:
        async with factory() as session:
            # Lock down guest browsing to prove KiCad token auth still works independently of web cookies
            await SettingsService.update_many(session, {"auth.allow_guest": False}, user_id=None)
            admin_user = (
                await session.execute(select(User).where(User.username == "admin"))
            ).scalar_one()
            drawer = await InventoryService.create_location(session, name="Rack B > Drawer 4")

            assert admin_user.id is not None
            part = await InventoryService.create_item(
                session,
                name="4.7k 0603 Resistor",
                user_id=admin_user.id,
                plugin_type="electronics",
                category_path=["Passives", "Resistors"],
                attributes={
                    "component_class": "resistor",
                    "mpn": "RC0603FR-074K7L",
                    "manufacturer": "Yageo",
                    "value": "4.7k",
                    "footprint": "R_0603_1608Metric",
                    "datasheet_url": "https://example.org/rc0603.pdf",
                },
            )
            assert part.id is not None and drawer.id is not None and part.category_id is not None
            await InventoryService.adjust_stock(
                session,
                item_id=part.id,
                storage_location_id=drawer.id,
                user_id=admin_user.id,
                delta=120,
                reason=TransactionReason.INVENTORY,
            )
            part_id = int(part.id)
            cat_id = str(part.category_id)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            # 1. Without configured token, KiCad read-only endpoints respond with valid v1 JSON
            root_ok = await client.get("/api/integrations/kicad/v1/")
            assert root_ok.status_code == 200
            assert root_ok.json() == {"categories": "", "parts": ""}

            cats = (await client.get("/api/integrations/kicad/v1/categories.json")).json()
            assert isinstance(cats, list) and len(cats) >= 1
            assert any(c["id"] == cat_id and "Resistors" in c["name"] for c in cats)

            cat_parts = (
                await client.get(f"/api/integrations/kicad/v1/parts/category/{cat_id}.json")
            ).json()
            assert any(p["id"] == str(part_id) and "120 pcs" in p["description"] for p in cat_parts)

            detail = (await client.get(f"/api/integrations/kicad/v1/parts/{part_id}.json")).json()
            assert detail["id"] == str(part_id)
            assert detail["name"] == "4.7k 0603 Resistor"
            assert detail["symbolIdStr"] == "Device:R"
            assert detail["exclude_from_bom"] == "False"
            assert detail["exclude_from_board"] == "False"
            fields = detail["fields"]
            assert fields["reference"] == {"value": "R", "visible": "True"}
            assert fields["value"] == {"value": "4.7k", "visible": "True"}
            assert "R_0603_1608Metric" in fields["footprint"]["value"]
            assert fields["datasheet"]["value"] == "https://example.org/rc0603.pdf"
            assert fields["MPN"]["value"] == "RC0603FR-074K7L"
            assert fields["Stock"]["value"] == "120 pcs"
            assert "Rack B" in fields["Location"]["value"]

            # 2. Admin configures an API token & downloads .kicad_httplib
            await client.post(
                "/api/auth/login",
                json={"username": "admin", "password": "adminpass123"},
            )
            save_tok = await client.post(
                "/api/admin/settings/kicad",
                json={
                    "enabled": True,
                    "library_name": "Makerspace BEAKER Parts",
                    "api_token": "bkr_secret_kicad_tok_77",
                },
            )
            assert save_tok.status_code == 200
            assert save_tok.json()["api_token"] == SECRET_MASK

            httplib_dl = await client.get("/admin/kicad/beaker.kicad_httplib")
            assert httplib_dl.status_code == 200
            httplib_doc = httplib_dl.json()
            assert httplib_doc["meta"]["version"] == 1.0
            assert httplib_doc["name"] == "Makerspace BEAKER Parts"
            assert httplib_doc["source"]["type"] == "REST_API"
            assert httplib_doc["source"]["api_version"] == "v1"
            assert httplib_doc["source"]["token"] == "bkr_secret_kicad_tok_77"
            assert httplib_doc["source"]["root_url"].endswith("/api/integrations/kicad")

            await client.post("/api/auth/logout")

            # 3. Unauthenticated KiCad client without token gets 401; with Authorization: Token gets 200
            unauth = await client.get("/api/integrations/kicad/v1/categories.json")
            assert unauth.status_code == 401

            authed = await client.get(
                f"/api/integrations/kicad/v1/parts/{part_id}.json",
                headers={"Authorization": "Token bkr_secret_kicad_tok_77"},
            )
            assert authed.status_code == 200
            assert authed.json()["fields"]["MPN"]["value"] == "RC0603FR-074K7L"
    finally:
        await dispose_engine()
