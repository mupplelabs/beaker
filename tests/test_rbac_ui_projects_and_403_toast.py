from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import ProjectCollaborator, Role, TransactionReason, User
from app.services import AuthService, InventoryService, ProjectService


@pytest.fixture()
async def rbac_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_rbac_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

        roles = {
            r.name: r
            for r in (await session.execute(select(Role))).scalars().all()
        }
        alice = User(
            username="alice",
            display_name="Alice Member",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        bob = User(
            username="bob",
            display_name="Bob Member",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        carol = User(
            username="carol",
            display_name="Carol Maintainer",
            role_id=roles["maintainer"].id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        session.add_all([alice, bob, carol])
        await session.commit()
        await session.refresh(alice)
        await session.refresh(bob)
        await session.refresh(carol)

        bin_a = await InventoryService.create_location(
            session,
            name="Regal A1",
            description="SMD Drawer",
        )
        item = await InventoryService.create_item(
            session,
            name="NE555P Timer IC",
            plugin_type="electronics",
            unit="pcs",
            min_quantity=2,
            attributes={"value": "NE555P", "package": "DIP-8"},
            user_id=alice.id,
        )
        await InventoryService.adjust_stock(
            session,
            item_id=item.id,
            storage_location_id=bin_a.id,
            user_id=alice.id,
            delta=15,
            reason=TransactionReason.INVENTORY,
        )

        system_user = (
            await session.execute(select(User).where(User.username == "system"))
        ).scalar_one()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield {
            "client": client,
            "factory": factory,
            "bin_id": bin_a.id,
            "item_id": item.id,
            "users": {
                "alice": alice,
                "bob": bob,
                "carol": carol,
                "system": system_user,
            },
        }

    await dispose_engine()
    get_settings.cache_clear()


async def test_guest_strict_view_only_ui_gating_and_capture_route_protection(rbac_env) -> None:
    client: AsyncClient = rbac_env["client"]
    bin_id: int = rbac_env["bin_id"]
    item_id: int = rbac_env["item_id"]

    # Unauthenticated request in AUTH_MODE=local resolves to guest (item:read, hardware:trigger only)
    client.cookies.clear()

    # 1. Dashboard: no + Capture buttons, no Projects nav, no manual item create form, no -1/+1 stock buttons
    dash = await client.get("/")
    assert dash.status_code == 200
    dhtml = dash.text
    assert 'id="topbar-capture-btn"' not in dhtml
    assert 'href="/items/capture"' not in dhtml
    assert 'href="/projects"' not in dhtml
    assert 'id="capture-analyze-form"' not in dhtml
    assert 'id="capture-manual-form"' not in dhtml
    assert 'action="/items/create"' not in dhtml
    assert 'action="/stocks/adjust"' not in dhtml
    assert 'id="beaker-toast-region"' in dhtml
    assert "NE555P Timer IC" in dhtml

    # 2. Inventory table: items readable, no -1/+1 or /stocks/adjust forms, no + Capture CTA
    inv = await client.get("/inventory?domain=electronics")
    assert inv.status_code == 200
    assert "NE555P Timer IC" in inv.text
    assert 'action="/stocks/adjust"' not in inv.text
    assert 'href="/items/capture"' not in inv.text

    # 3. Locations index & location detail pane: tree & stock visible, no create/edit/delete/photo or + Capture or -1/+1
    locs = await client.get(f"/locations?selected={bin_id}")
    assert locs.status_code == 200
    lhtml = locs.text
    assert "Regal A1" in lhtml
    assert 'action="/locations/create"' not in lhtml
    assert f'action="/locations/{bin_id}/update"' not in lhtml
    assert f'action="/locations/{bin_id}/delete"' not in lhtml
    assert f'action="/locations/{bin_id}/photo"' not in lhtml
    assert "/items/capture" not in lhtml
    assert 'action="/stocks/adjust"' not in lhtml

    # 4. Item detail page & quick-view drawer: stock quantities visible, no -1/+1, no custom delta, no assign-location form
    detail = await client.get(f"/items/{item_id}")
    assert detail.status_code == 200
    ihtml = detail.text
    assert "NE555P Timer IC" in ihtml
    assert "15" in ihtml
    assert 'action="/stocks/adjust"' not in ihtml
    assert 'id="assign-another-loc-btn"' not in ihtml
    assert f'action="/items/{item_id}/update"' not in ihtml

    drawer = await client.get(f"/items/{item_id}/drawer")
    assert drawer.status_code == 200
    assert "NE555P Timer IC" in drawer.text
    assert 'action="/stocks/adjust"' not in drawer.text
    assert "btn-stepper" not in drawer.text

    # 5. GET /items/capture is protected: returns 403 View-Only notice (no Capture Studio) for browser, 403 JSON for HTMX/JSON
    cap_html = await client.get("/items/capture", headers={"Accept": "text/html"})
    assert cap_html.status_code == 403
    assert 'data-testid="rbac-forbidden-view"' in cap_html.text
    assert "item:create" in cap_html.text
    assert 'id="capture-analyze-form"' not in cap_html.text
    assert 'id="capture-review-stage"' not in cap_html.text

    cap_htmx = await client.get("/items/capture", headers={"HX-Request": "true"})
    assert cap_htmx.status_code == 403
    assert cap_htmx.headers.get("HX-Retarget") == "#global-error-banner-slot"
    assert cap_htmx.headers.get("HX-Reswap") == "innerHTML"
    assert "HX-Trigger" not in cap_htmx.headers
    assert "Missing required permission: item:create" in cap_htmx.text


async def test_forced_posts_return_403_and_frontend_triggers_localized_toast_and_resets_spinners(
    rbac_env,
) -> None:
    client: AsyncClient = rbac_env["client"]
    bin_id: int = rbac_env["bin_id"]
    item_id: int = rbac_env["item_id"]
    client.cookies.clear()

    # 1. Server-side forced POSTs as guest return structured 403 JSON payloads
    r_job = await client.post("/items/capture/jobs", data={"prompt_text": "10k 0805"})
    assert r_job.status_code == 403
    assert r_job.json()["detail"] == "Missing required permission: item:create"
    assert r_job.json()["error_type"] == "client_error"

    r_item = await client.post("/items/create", data={"name": "Unauthorized Part"})
    assert r_item.status_code == 403
    assert r_item.json()["detail"] == "Missing required permission: item:create"
    assert r_item.json()["error_type"] == "client_error"

    r_loc = await client.post("/locations/create", data={"name": "Unauthorized Bin"})
    assert r_loc.status_code == 403
    assert r_loc.json()["detail"] == "Missing required permission: location:manage"
    assert r_loc.json()["error_type"] == "client_error"

    r_stock = await client.post(
        "/stocks/adjust",
        data={"item_id": str(item_id), "storage_location_id": str(bin_id), "delta": "-1"},
    )
    assert r_stock.status_code == 403
    assert r_stock.json()["detail"] == "Missing required permission: stock:adjust"
    assert r_stock.json()["error_type"] == "client_error"

    # 2. Verify beaker.js global htmx:responseError + window.fetch 403 interceptors & spinner resets in Node VM
    node_bin = shutil.which("node")
    assert node_bin is not None, "node binary required for JS toast verification"
    repo_root = Path(__file__).resolve().parents[1]
    de_dict = json.loads((repo_root / "app" / "locales" / "de.json").read_text(encoding="utf-8"))
    en_dict = json.loads((repo_root / "app" / "locales" / "en.json").read_text(encoding="utf-8"))

    js_test = f"""
    const fs = require("fs");
    const vm = require("vm");

    const deDict = {json.dumps(de_dict)};
    const enDict = {json.dumps(en_dict)};
    const responses = {{
      "/items/capture/jobs": {json.dumps(r_job.json())},
      "/items/create": {json.dumps(r_item.json())},
      "/locations/create": {json.dumps(r_loc.json())},
      "/stocks/adjust": {json.dumps(r_stock.json())},
    }};

    function makeEl(tag) {{
      const listeners = {{}};
      const classes = new Set();
      return {{
        tagName: String(tag || "DIV").toUpperCase(),
        id: "",
        className: "",
        textContent: "",
        innerHTML: "",
        attributes: {{}},
        children: [],
        parentNode: null,
        classList: {{
          add: (c) => classes.add(c),
          remove: (c) => classes.delete(c),
          contains: (c) => classes.has(c),
          toggle: (c, f) => {{
            if (f === undefined) {{
              if (classes.has(c)) {{ classes.delete(c); return false; }}
              classes.add(c); return true;
            }}
            if (f) classes.add(c); else classes.delete(c);
            return Boolean(f);
          }},
        }},
        setAttribute(k, v) {{ this.attributes[k] = String(v); }},
        getAttribute(k) {{ return k in this.attributes ? this.attributes[k] : null; }},
        hasAttribute(k) {{ return k in this.attributes; }},
        removeAttribute(k) {{ delete this.attributes[k]; }},
        appendChild(child) {{
          child.parentNode = this;
          this.children.push(child);
          return child;
        }},
        removeChild(child) {{
          this.children = this.children.filter((c) => c !== child);
          child.parentNode = null;
        }},
        addEventListener(ev, fn) {{
          (listeners[ev] = listeners[ev] || []).push(fn);
        }},
        dispatchEvent(ev) {{
          (listeners[ev.type] || []).forEach((fn) => fn(ev));
          return true;
        }},
        querySelector() {{ return null; }},
        querySelectorAll() {{ return []; }},
      }};
    }}

    const docListeners = {{}};
    const winListeners = {{}};
    const toastRegion = makeEl("div");
    toastRegion.id = "beaker-toast-region";
    const spinnerBtn = makeEl("button");
    spinnerBtn.classList.add("htmx-request");
    const dropzone = makeEl("label");
    dropzone.classList.add("is-submitting");
    const bodyEl = makeEl("body");

    const registeredAlpine = {{}};
    const rawFetchCalls = [];
    async function baseFetch(url, init) {{
      rawFetchCalls.push({{ url, init }});
      const bodyStr = JSON.stringify(responses[url] || {{ detail: "Forbidden" }});
      return {{
        ok: false,
        status: 403,
        headers: {{
          get: (h) => String(h).toLowerCase() === "content-type" ? "application/json" : null,
        }},
        clone() {{
          return {{
            headers: this.headers,
            async json() {{ return JSON.parse(bodyStr); }},
            async text() {{ return bodyStr; }},
          }};
        }},
        async json() {{ return JSON.parse(bodyStr); }},
      }};
    }}

    const sandbox = {{
      console,
      setTimeout: (fn) => 1,
      clearTimeout: () => {{}},
      CustomEvent: function CustomEvent(type, opts) {{
        this.type = type;
        this.detail = (opts && opts.detail) || null;
      }},
      window: null,
      document: {{
        readyState: "complete",
        documentElement: makeEl("html"),
        body: bodyEl,
        createElement: makeEl,
        getElementById: (id) => (id === "beaker-toast-region" ? toastRegion : null),
        addEventListener(ev, fn) {{
          (docListeners[ev] = docListeners[ev] || []).push(fn);
        }},
        dispatchEvent(ev) {{
          (docListeners[ev.type] || []).forEach((fn) => fn(ev));
        }},
        querySelectorAll(sel) {{
          if (sel === ".htmx-request") return spinnerBtn.classList.contains("htmx-request") ? [spinnerBtn] : [];
          if (sel === ".capture-dropzone.is-submitting") return dropzone.classList.contains("is-submitting") ? [dropzone] : [];
          return [];
        }},
      }},
      Alpine: {{
        data(name, factory) {{
          registeredAlpine[name] = factory;
        }},
      }},
    }};
    sandbox.window = {{
      BEAKER_I18N: deDict,
      document: sandbox.document,
      fetch: baseFetch,
      Alpine: sandbox.Alpine,
      innerWidth: 1440,
      location: {{ search: "", pathname: "/" }},
      localStorage: {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }},
      sessionStorage: {{ getItem: () => null, setItem: () => {{}} }},
      addEventListener(ev, fn) {{
        (winListeners[ev] = winListeners[ev] || []).push(fn);
      }},
      dispatchEvent(ev) {{
        (winListeners[ev.type] || []).forEach((fn) => fn(ev));
      }},
    }};

    vm.createContext(sandbox);
    const code = fs.readFileSync("app/static/js/beaker.js", "utf8");
    vm.runInContext(code, sandbox);
    (docListeners["alpine:init"] || []).forEach((fn) => fn());

    (async () => {{
      // Mount appShell & multimodalCapture with active loading/spinner states
      const shell = registeredAlpine.appShell(true, "job-999", false);
      shell.itemDrawerLoading = true;
      shell.init();

      const cap = registeredAlpine.multimodalCapture();
      cap.$el = makeEl("section");
      cap.$el.dataset = {{ userId: "0", autoSubmitPhoto: "true", clearInspectorOnInit: "false" }};
      cap.init();
      cap.photoSubmitting = true;

      // A) Native fetch POST /items/capture/jobs -> 403 triggers German toast + resets spinners & busy states
      const respJob = await sandbox.window.fetch("/items/capture/jobs", {{ method: "POST" }});
      if (respJob.status !== 403) throw new Error("Expected 403 from wrapped fetch");
      if (cap.photoSubmitting !== false) throw new Error("photoSubmitting was not reset on 403");
      if (shell.aiJobRunning !== false) throw new Error("aiJobRunning was not reset on 403");
      if (shell.itemDrawerLoading !== false) throw new Error("itemDrawerLoading was not reset on 403");
      if (spinnerBtn.classList.contains("htmx-request")) throw new Error(".htmx-request not cleared");
      if (dropzone.classList.contains("is-submitting")) throw new Error(".is-submitting not cleared");
      if (toastRegion.children.length !== 1) throw new Error("Expected 1 toast after fetch 403");
      const firstMsg = toastRegion.children[0].children[1].textContent;
      if (firstMsg !== "Fehlende Berechtigung: item:create (Nur-Lese-Zugriff aktiv)") {{
        throw new Error("Unexpected DE toast: " + firstMsg);
      }}

      // B) HTMX htmx:responseError on /locations/create & /stocks/adjust (DE)
      sandbox.window.__beakerLastToastAt = 0;
      sandbox.document.dispatchEvent({{
        type: "htmx:responseError",
        detail: {{
          xhr: {{
            status: 403,
            responseText: JSON.stringify(responses["/locations/create"]),
          }},
        }},
      }});
      const locMsg = toastRegion.children[1].children[1].textContent;
      if (locMsg !== "Fehlende Berechtigung: location:manage (Nur-Lese-Zugriff aktiv)") {{
        throw new Error("Unexpected location 403 toast: " + locMsg);
      }}

      sandbox.window.__beakerLastToastAt = 0;
      sandbox.document.dispatchEvent({{
        type: "htmx:responseError",
        detail: {{
          xhr: {{
            status: 403,
            responseText: JSON.stringify(responses["/stocks/adjust"]),
          }},
        }},
      }});
      const stockMsg = toastRegion.children[2].children[1].textContent;
      if (stockMsg !== "Fehlende Berechtigung: stock:adjust (Nur-Lese-Zugriff aktiv)") {{
        throw new Error("Unexpected stock 403 toast: " + stockMsg);
      }}

      // C) English i18n toast on /items/create
      sandbox.window.BEAKER_I18N = enDict;
      sandbox.window.__beakerLastToastAt = 0;
      await sandbox.window.fetch("/items/create", {{ method: "POST" }});
      const enMsg = toastRegion.children[3].children[1].textContent;
      if (enMsg !== "Missing permission: item:create (read-only access active)") {{
        throw new Error("Unexpected EN toast: " + enMsg);
      }}

      console.log("RBAC_TOAST_JS_OK");
    }})().catch((err) => {{
      console.error(err);
      process.exit(1);
    }});
    """
    proc = subprocess.run(
        [node_bin, "-e", js_test],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"JS 403 toast check failed:\n{proc.stdout}\n{proc.stderr}"
    assert "RBAC_TOAST_JS_OK" in proc.stdout


async def test_project_and_bom_visibility_restricted_to_owner_collaborators_and_admin(
    rbac_env,
) -> None:
    client: AsyncClient = rbac_env["client"]
    item_id: int = rbac_env["item_id"]
    users = rbac_env["users"]
    alice = users["alice"]
    bob = users["bob"]
    carol = users["carol"]

    async with rbac_env["factory"]() as session:
        proj_alice = await ProjectService.create_project(
            session,
            name="Alice Synth VCO",
            description="Private Eurorack module",
            owner_user_id=alice.id,
        )
        await ProjectService.add_bom_item(
            session, proj_alice.id, item_id=item_id, required_quantity=2, notes="U1, U2"
        )
        proj_bob = await ProjectService.create_project(
            session,
            name="Bob Lab PSU",
            description="Bench power supply",
            owner_user_id=bob.id,
        )
        alice_pid = proj_alice.id
        bob_pid = proj_bob.id

    # 1. Guest: sees no Projects link, GET /projects -> 403, GET /projects/{id} -> 403, illuminate -> 403
    client.cookies.clear()
    g_list = await client.get("/projects")
    assert g_list.status_code == 403
    assert "Alice Synth VCO" not in g_list.text
    assert "Bob Lab PSU" not in g_list.text

    g_detail = await client.get(f"/projects/{alice_pid}")
    assert g_detail.status_code == 403
    assert "Alice Synth VCO" not in g_detail.text
    assert "NE555P" not in g_detail.text

    g_illum = await client.post(f"/projects/{alice_pid}/illuminate")
    assert g_illum.status_code == 403

    # 2. Alice (member): sees ONLY her own project, gets 403 on Bob's project & BOM mutations
    client.cookies.set("beaker_user", "alice")
    a_list = await client.get("/projects")
    assert a_list.status_code == 200
    assert "Alice Synth VCO" in a_list.text
    assert "Bob Lab PSU" not in a_list.text

    assert (await client.get(f"/projects/{bob_pid}")).status_code == 403
    assert (
        await client.post(
            f"/projects/{bob_pid}/bom/add",
            data={"item_ref": str(item_id), "required_quantity": "1"},
        )
    ).status_code == 403
    assert (
        await client.post(f"/projects/{bob_pid}/update", data={"name": "Hijack"})
    ).status_code == 403
    assert (await client.post(f"/projects/{bob_pid}/checkout")).status_code == 403
    assert (await client.post(f"/projects/{bob_pid}/delete")).status_code == 403

    # Alice sees Access & Collaborators card (with Add people + empty Manage access) and Danger Zone on her own project
    a_detail = await client.get(f"/projects/{alice_pid}")
    assert a_detail.status_code == 200
    assert 'id="project-access-card"' in a_detail.text
    assert 'id="project-collaborators-panel"' in a_detail.text
    assert 'id="project-collaborator-add-form"' in a_detail.text
    assert 'data-testid="collab-empty-row"' in a_detail.text
    assert "Noch keine Mitwirkenden hinzugefügt." in a_detail.text
    assert "Privates Projekt — Nur du, direkte Mitwirkende und Werkstatt-Admins können dieses Projekt sehen." in a_detail.text
    assert 'id="project-danger-zone"' in a_detail.text

    # 3. Carol (maintainer): sees NO projects until invited
    client.cookies.set("beaker_user", "carol")
    c_list_before = await client.get("/projects")
    assert c_list_before.status_code == 200
    assert "Alice Synth VCO" not in c_list_before.text
    assert "Bob Lab PSU" not in c_list_before.text
    assert (await client.get(f"/projects/{alice_pid}")).status_code == 403

    # 4. Alice invites Bob as editor, Carol as viewer, and system admin -> leaving 0 candidates (form stays visible & disabled!)
    client.cookies.set("beaker_user", "alice")
    add_bob = await client.post(
        f"/projects/{alice_pid}/collaborators",
        data={"user_id": str(bob.id), "access_level": "editor"},
        follow_redirects=False,
    )
    assert add_bob.status_code == 303
    add_carol = await client.post(
        f"/projects/{alice_pid}/collaborators",
        data={"user_id": str(carol.id), "access_level": "editor"},
        follow_redirects=False,
    )
    assert add_carol.status_code == 303
    # Change Carol's role inline from editor -> viewer via POST /projects/{id}/collaborators/{user_id}/role
    change_carol_role = await client.post(
        f"/projects/{alice_pid}/collaborators/{carol.id}/role",
        data={"access_level": "viewer"},
        follow_redirects=False,
    )
    assert change_carol_role.status_code == 303

    # Also test 0-candidates disabled Add people state by temporarily adding system user, verifying UI, then removing system user
    system_user = users["system"]
    await client.post(
        f"/projects/{alice_pid}/collaborators",
        data={"user_id": str(system_user.id), "access_level": "viewer"},
        follow_redirects=False,
    )
    a_detail_no_cand = await client.get(f"/projects/{alice_pid}")
    assert 'id="project-collaborator-add-form"' in a_detail_no_cand.text
    assert 'data-testid="collab-no-candidates-hint"' in a_detail_no_cand.text
    assert "Keine weiteren aktiven Werkstatt-Nutzer verfügbar — lege zuerst Nutzer unter Admin & Einstellungen an." in a_detail_no_cand.text
    await client.post(
        f"/projects/{alice_pid}/collaborators/{system_user.id}/remove",
        follow_redirects=False,
    )

    async with rbac_env["factory"]() as session:
        collab_rows = (
            await session.execute(
                select(ProjectCollaborator).where(ProjectCollaborator.project_id == alice_pid)
            )
        ).scalars().all()
        assert {(c.user_id, c.role) for c in collab_rows} == {
            (bob.id, "editor"),
            (carol.id, "viewer"),
        }

    # 5. Bob (editor collaborator) now sees both Bob Lab PSU and Alice Synth VCO, can edit BOM,
    #    sees read-only Manage access list, and CANNOT manage collaborators, change visibility, or delete Alice's project
    client.cookies.set("beaker_user", "bob")
    b_list = await client.get("/projects")
    assert b_list.status_code == 200
    assert "Bob Lab PSU" in b_list.text
    assert "Alice Synth VCO" in b_list.text

    b_shared_detail = await client.get(f"/projects/{alice_pid}")
    assert b_shared_detail.status_code == 200
    assert "NE555P Timer IC" in b_shared_detail.text
    assert 'id="bom-add-form"' in b_shared_detail.text
    assert 'id="project-access-card"' in b_shared_detail.text
    assert 'data-collaborator-username="bob"' in b_shared_detail.text
    assert 'id="project-collaborators-panel"' not in b_shared_detail.text
    assert 'id="project-collaborator-add-form"' not in b_shared_detail.text
    assert f'/projects/{alice_pid}/collaborators/{carol.id}/role' not in b_shared_detail.text
    assert f'/projects/{alice_pid}/collaborators/{carol.id}/remove' not in b_shared_detail.text
    assert 'id="project-danger-zone"' not in b_shared_detail.text

    b_bom_add = await client.post(
        f"/projects/{alice_pid}/bom/add",
        data={"item_ref": str(item_id), "required_quantity": "1"},
        follow_redirects=False,
    )
    assert b_bom_add.status_code == 303
    assert (
        await client.post(
            f"/projects/{alice_pid}/collaborators",
            data={"user_id": str(carol.id), "access_level": "editor"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/projects/{alice_pid}/collaborators/{carol.id}/role",
            data={"access_level": "editor"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/projects/{alice_pid}/visibility",
            data={"visibility": "public"},
        )
    ).status_code == 403
    assert (await client.post(f"/projects/{alice_pid}/delete")).status_code == 403

    # 6. Carol (viewer collaborator) can view Alice Synth VCO in read-only mode, cannot mutate BOM
    client.cookies.set("beaker_user", "carol")
    c_list_after = await client.get("/projects")
    assert c_list_after.status_code == 200
    assert "Alice Synth VCO" in c_list_after.text
    assert "Bob Lab PSU" not in c_list_after.text

    c_detail = await client.get(f"/projects/{alice_pid}")
    assert c_detail.status_code == 200
    assert "NE555P Timer IC" in c_detail.text
    assert 'id="bom-add-form"' not in c_detail.text
    assert 'id="project-checkout-form"' not in c_detail.text
    assert 'id="project-collaborators-panel"' not in c_detail.text
    assert (
        await client.post(
            f"/projects/{alice_pid}/bom/add",
            data={"item_ref": str(item_id), "required_quantity": "1"},
        )
    ).status_code == 403

    # 7. Admin sees ALL projects and can manage collaborators on any project
    client.cookies.set("beaker_user", "system")
    adm_list = await client.get("/projects")
    assert adm_list.status_code == 200
    assert "Alice Synth VCO" in adm_list.text
    assert "Bob Lab PSU" in adm_list.text
    adm_bob_detail = await client.get(f"/projects/{bob_pid}")
    assert adm_bob_detail.status_code == 200
    assert 'id="project-collaborators-panel"' in adm_bob_detail.text

    # 8. Alice removes Bob -> Bob immediately loses access
    client.cookies.set("beaker_user", "alice")
    rem_bob = await client.post(
        f"/projects/{alice_pid}/collaborators/{bob.id}/remove",
        follow_redirects=False,
    )
    assert rem_bob.status_code == 303

    client.cookies.set("beaker_user", "bob")
    b_list_after_rem = await client.get("/projects")
    assert "Alice Synth VCO" not in b_list_after_rem.text
    assert (await client.get(f"/projects/{alice_pid}")).status_code == 403


async def test_project_private_vs_public_visibility_roles_ui_and_mutation_guards(
    rbac_env,
) -> None:
    client: AsyncClient = rbac_env["client"]
    item_id: int = rbac_env["item_id"]
    users = rbac_env["users"]
    alice = users["alice"]
    bob = users["bob"]
    carol = users["carol"]
    system_admin = users["system"]

    # 1. Alice creates one private (default) and one public project via POST /projects
    client.cookies.set("beaker_user", "alice")
    create_priv = await client.post(
        "/projects",
        data={"name": "Alice Secret Prototype", "description": "Private R&D"},
        follow_redirects=False,
    )
    assert create_priv.status_code == 303
    priv_id = int(create_priv.headers["location"].split("?")[0].rsplit("/", 1)[1])

    create_pub = await client.post(
        "/projects/create",
        data={
            "name": "Open Lab Oscilloscope Probe",
            "description": "Shared workshop reference design",
            "visibility": "public",
        },
        follow_redirects=False,
    )
    assert create_pub.status_code == 303
    pub_id = int(create_pub.headers["location"].split("?")[0].rsplit("/", 1)[1])

    # Add a BOM line (quantity exceeding stock=15 so shortage button would appear for editors)
    add_line = await client.post(
        f"/projects/{pub_id}/bom/add",
        data={"item_ref": str(item_id), "required_quantity": "20", "notes": "IC1"},
        follow_redirects=False,
    )
    assert add_line.status_code == 303

    # Invite Carol as explicit editor collaborator on the public project via POST /projects/{id}/collaborators
    add_carol_editor = await client.post(
        f"/projects/{pub_id}/collaborators",
        data={"user_id": str(carol.id), "access_level": "editor"},
        follow_redirects=False,
    )
    assert add_carol_editor.status_code == 303

    # 2. Verify ProjectService.get_effective_project_role across all user roles
    async with rbac_env["factory"]() as session:
        from app.models import Project, ProjectBomItem
        from app.services.auth_service import CurrentUserContext

        proj_priv = await session.get(Project, priv_id)
        proj_pub = await session.get(Project, pub_id)
        assert proj_priv is not None and proj_priv.visibility == "private"
        assert proj_pub is not None and proj_pub.visibility == "public"

        bom_row = (
            await session.execute(select(ProjectBomItem).where(ProjectBomItem.project_id == pub_id))
        ).scalar_one()
        pub_bom_id = bom_row.id

        roles_by_name = {
            r.name: r for r in (await session.execute(select(Role))).scalars().all()
        }
        alice_ctx = CurrentUserContext(user=alice, role=roles_by_name["member"])
        bob_ctx = CurrentUserContext(user=bob, role=roles_by_name["member"])
        carol_ctx = CurrentUserContext(user=carol, role=roles_by_name["maintainer"])
        admin_ctx = CurrentUserContext(user=system_admin, role=roles_by_name["admin"])
        guest_ctx = await AuthService.resolve_current_user(session, request=None)

        # Owner & Admin -> "owner"
        assert await ProjectService.get_effective_project_role(session, proj_priv, alice_ctx) == "owner"
        assert await ProjectService.get_effective_project_role(proj_pub, alice_ctx) == "owner"
        assert await ProjectService.get_effective_project_role(session, proj_priv, admin_ctx) == "owner"
        assert await ProjectService.get_effective_project_role(session, proj_pub, admin_ctx) == "owner"

        # Explicit editor collaborator -> "editor" on public project
        assert await ProjectService.get_effective_project_role(session, proj_priv, carol_ctx) == "none"
        assert await ProjectService.get_effective_project_role(session, proj_pub, carol_ctx) == "editor"

        # Normal member without collaborator entry -> "none" on private, "viewer" on public
        assert await ProjectService.get_effective_project_role(session, proj_priv, bob_ctx) == "none"
        assert await ProjectService.get_effective_project_role(proj_pub, bob_ctx) == "viewer"

        # Guest -> "none" on both private and public by default
        assert await ProjectService.get_effective_project_role(session, proj_priv, guest_ctx) == "none"
        assert await ProjectService.get_effective_project_role(session, proj_pub, guest_ctx) == "none"

        # Guest with explicit project:read_public -> "viewer" on public, still "none" on private
        guest_public_role = Role(
            id=roles_by_name["guest"].id,
            name="guest",
            permissions=["item:read", "hardware:trigger", "project:read_public"],
        )
        guest_pub_ctx = CurrentUserContext(user=guest_ctx.user, role=guest_public_role)
        assert await ProjectService.get_effective_project_role(session, proj_priv, guest_pub_ctx) == "none"
        assert await ProjectService.get_effective_project_role(session, proj_pub, guest_pub_ctx) == "viewer"

    # 3. Owner view: sees Private & Public badges + Owner badge + Access & Collaborators status + Danger Zone (without visibility select in Project settings)
    a_index = await client.get("/projects")
    assert a_index.status_code == 200
    assert 'data-project-visibility="private"' in a_index.text
    assert 'data-project-visibility="public"' in a_index.text
    assert 'data-project-role="owner"' in a_index.text

    a_pub_detail = await client.get(f"/projects/{pub_id}")
    assert a_pub_detail.status_code == 200
    assert 'data-testid="project-public-info"' in a_pub_detail.text
    assert "Öffentliches Projekt — Für alle aktiven Werkstatt-Mitglieder als Betrachter sichtbar; nur du und Bearbeiter können das Projekt bearbeiten oder Bauteile ausbuchen." in a_pub_detail.text
    assert 'id="edit-project-visibility"' not in a_pub_detail.text
    assert 'id="project-danger-zone"' in a_pub_detail.text
    assert "Dieses Projekt ist derzeit öffentlich." in a_pub_detail.text
    assert 'id="project-public-visibility-switch"' in a_pub_detail.text
    assert 'role="switch"' in a_pub_detail.text
    assert f'action="/projects/{pub_id}/visibility"' in a_pub_detail.text
    assert f'action="/projects/{pub_id}/collaborators/{carol.id}/role"' in a_pub_detail.text

    # 4. Normal member (Bob, not a collaborator):
    #    - private project hidden from GET /projects and returns 403 on GET /projects/{priv_id}
    #    - public project visible in GET /projects with Public + Viewer badges
    #    - public detail page is strict View-Only (hides Add Part, Checkout, Restock, Collaborators, Project settings)
    #    - all mutating POST endpoints return 403 Forbidden
    client.cookies.set("beaker_user", "bob")
    b_index = await client.get("/projects")
    assert b_index.status_code == 200
    assert "Alice Secret Prototype" not in b_index.text
    assert "Open Lab Oscilloscope Probe" in b_index.text
    assert 'data-project-visibility="public"' in b_index.text
    assert 'data-project-role="viewer"' in b_index.text

    assert (await client.get(f"/projects/{priv_id}")).status_code == 403

    b_pub_detail = await client.get(f"/projects/{pub_id}")
    assert b_pub_detail.status_code == 200
    bhtml = b_pub_detail.text
    assert "Open Lab Oscilloscope Probe" in bhtml
    assert "NE555P Timer IC" in bhtml
    assert 'data-testid="project-viewer-readonly-notice"' in bhtml
    assert 'id="bom-add-form"' not in bhtml
    assert 'id="bom-add-btn"' not in bhtml
    assert 'id="project-checkout-form"' not in bhtml
    assert 'id="project-checkout-btn"' not in bhtml
    assert 'id="restock-all-shortages-btn"' not in bhtml
    assert 'id="project-collaborators-panel"' not in bhtml
    assert 'id="project-collaborator-add-form"' not in bhtml
    assert 'id="project-settings-panel"' not in bhtml
    assert 'id="project-danger-zone"' not in bhtml
    assert 'id="project-access-card"' in bhtml
    assert f'/projects/{pub_id}/collaborators/{carol.id}/role' not in bhtml
    assert f'/projects/{pub_id}/collaborators/{carol.id}/remove' not in bhtml
    assert f'/projects/{pub_id}/bom/{pub_bom_id}/update' not in bhtml
    assert f'/projects/{pub_id}/bom/{pub_bom_id}/delete' not in bhtml

    # Backend 403 enforcement on every mutating POST endpoint for Viewer member
    assert (
        await client.post(
            f"/projects/{pub_id}/bom/add",
            data={"item_ref": str(item_id), "required_quantity": "1"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/projects/{pub_id}/bom/{pub_bom_id}/update",
            data={"required_quantity": "5"},
        )
    ).status_code == 403
    assert (
        await client.post(f"/projects/{pub_id}/bom/{pub_bom_id}/delete")
    ).status_code == 403
    assert (await client.post(f"/projects/{pub_id}/checkout")).status_code == 403
    assert (await client.post(f"/projects/{pub_id}/restock-shortages")).status_code == 403
    assert (
        await client.post(
            f"/projects/{pub_id}/update",
            data={"name": "Unauthorized Rename"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/projects/{pub_id}/visibility",
            data={"visibility": "private"},
        )
    ).status_code == 403
    assert (await client.post(f"/projects/{pub_id}/delete")).status_code == 403
    assert (
        await client.post(
            f"/projects/{pub_id}/collaborators",
            data={"user_id": str(bob.id), "access_level": "editor"},
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/projects/{pub_id}/collaborators/{carol.id}/role",
            data={"access_level": "viewer"},
        )
    ).status_code == 403
    assert (
        await client.post(f"/projects/{pub_id}/collaborators/{carol.id}/remove")
    ).status_code == 403

    # 5. Editor collaborator (Carol) on public project sees Editor badge and edit controls,
    #    can edit BOM, sees read-only Manage access list, still cannot manage collaborators, change visibility, or delete project
    client.cookies.set("beaker_user", "carol")
    c_index = await client.get("/projects")
    assert c_index.status_code == 200
    assert "Open Lab Oscilloscope Probe" in c_index.text
    assert 'data-project-role="editor"' in c_index.text

    c_pub_detail = await client.get(f"/projects/{pub_id}")
    assert c_pub_detail.status_code == 200
    assert 'id="bom-add-form"' in c_pub_detail.text
    assert 'id="project-checkout-form"' in c_pub_detail.text
    assert 'id="project-settings-panel"' in c_pub_detail.text
    assert 'id="edit-project-visibility"' not in c_pub_detail.text
    assert 'id="project-collaborators-panel"' not in c_pub_detail.text
    assert 'id="project-danger-zone"' not in c_pub_detail.text
    assert (
        await client.post(
            f"/projects/{pub_id}/bom/{pub_bom_id}/update",
            data={"required_quantity": "10", "notes": "IC1"},
            follow_redirects=False,
        )
    ).status_code == 303
    assert (
        await client.post(
            f"/projects/{pub_id}/visibility",
            data={"visibility": "private"},
        )
    ).status_code == 403

    # 6. Guest cannot access even the public project by default
    client.cookies.clear()
    assert (await client.get("/projects")).status_code == 403
    assert (await client.get(f"/projects/{pub_id}")).status_code == 403

    # 7. Admin sees both private and public projects as Owner and can toggle visibility via POST /projects/{id}/visibility in Danger Zone
    client.cookies.set("beaker_user", "system")
    adm_index = await client.get("/projects")
    assert adm_index.status_code == 200
    assert "Alice Secret Prototype" in adm_index.text
    assert "Open Lab Oscilloscope Probe" in adm_index.text

    toggle_to_priv = await client.post(
        f"/projects/{pub_id}/visibility",
        data={"visibility": "private"},
        follow_redirects=False,
    )
    assert toggle_to_priv.status_code == 303

    adm_priv_detail = await client.get(f"/projects/{pub_id}")
    assert "Dieses Projekt ist derzeit privat." in adm_priv_detail.text
    assert "Privates Projekt — Nur du, direkte Mitwirkende und Werkstatt-Admins können dieses Projekt sehen." in adm_priv_detail.text

    # Bob immediately loses Viewer access once switched back to private
    client.cookies.set("beaker_user", "bob")
    b_after_priv = await client.get("/projects")
    assert "Open Lab Oscilloscope Probe" not in b_after_priv.text
    assert (await client.get(f"/projects/{pub_id}")).status_code == 403


async def test_project_detail_unified_header_two_tabs_and_standardized_primary_buttons(
    rbac_env,
) -> None:
    client: AsyncClient = rbac_env["client"]
    item_id: int = rbac_env["item_id"]
    client.cookies.set("beaker_user", "alice")

    created = await client.post(
        "/projects",
        data={"name": "Unified Workspace Test", "description": "Clean studio tabs", "visibility": "public"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    pid = int(created.headers["location"].split("?")[0].rsplit("/", 1)[1])

    # 1. Default view activates Bill of Materials tab, bundles readiness into header, removes loose section
    detail = await client.get(f"/projects/{pid}")
    assert detail.status_code == 200
    html = detail.text
    assert "x-data=\"{ activeTab: 'bom' }\"" in html
    assert 'data-testid="project-header-readiness"' in html
    assert 'id="bom-availability-heading"' not in html
    assert 'id="project-tab-bom"' in html
    assert 'id="project-tab-settings"' in html
    assert 'data-testid="project-bom-card"' in html
    assert 'class="project-settings-stack"' in html

    # Standardized btn-primary across + Add Part, + Add people, and Save Project (no btn-accent inside project workspace)
    shell_start = html.index('class="project-detail-shell"')
    shell_end = html.index("</main>", shell_start)
    shell_html = html[shell_start:shell_end]
    assert "btn-accent" not in shell_html
    for btn_id in ("bom-add-btn", "collab-add-btn", "save-project-settings-btn"):
        idx = shell_html.index(f'id="{btn_id}"')
        snippet = shell_html[max(0, idx - 80) : idx + 80]
        assert "btn-primary" in snippet, f"Expected btn-primary on {btn_id}, got: {snippet}"

    # 2. Adding a BOM item keeps activeTab on 'bom' and renders #bom-table inside the unified BOM card
    await client.post(
        f"/projects/{pid}/bom/add",
        data={"item_ref": str(item_id), "required_quantity": "2", "notes": "U1"},
        follow_redirects=False,
    )
    with_bom = await client.get(f"/projects/{pid}?saved=bom_added")
    assert "x-data=\"{ activeTab: 'bom' }\"" in with_bom.text
    assert 'id="bom-table"' in with_bom.text
    assert 'id="project-checkout-btn"' in with_bom.text

    # 3. PRG redirects from settings/visibility/collaborators or ?tab=settings auto-activate 'settings' tab
    settings_view = await client.get(f"/projects/{pid}?saved=visibility_updated")
    assert "x-data=\"{ activeTab: 'settings' }\"" in settings_view.text
    explicit_tab = await client.get(f"/projects/{pid}?tab=settings")
    assert "x-data=\"{ activeTab: 'settings' }\"" in explicit_tab.text

    # 4. Responsive CSS rules cover Desktop (1440x900) grids and Mobile (375x812) single-column collapse
    css_resp = await client.get("/static/css/beaker.css")
    assert css_resp.status_code == 200
    css = css_resp.text
    assert ".project-settings-stack" in css and "max-inline-size: 48rem;" in css
    assert "@media (max-width: 820px)" in css
    assert "@media (max-width: 640px)" in css


async def test_projects_overview_header_cta_and_new_project_modal_states(
    rbac_env,
) -> None:
    client: AsyncClient = rbac_env["client"]
    client.cookies.set("beaker_user", "alice")

    # 1. Empty projects list without active filter -> header + New Project btn, empty state visible, modal stays closed
    empty_resp = await client.get("/projects")
    assert empty_resp.status_code == 200
    empty_html = empty_resp.text
    empty_main = empty_html[empty_html.index('class="projects-overview-shell"') : empty_html.index("</main>")]
    assert 'class="page-header projects-page-header"' in empty_main
    assert 'id="open-new-project-modal-btn"' in empty_main
    assert 'class="empty-state"' in empty_main
    assert 'id="empty-state-new-project-btn"' in empty_main
    assert ("No projects yet" in empty_main or "Noch keine Projekte" in empty_main)
    assert 'id="new-project-modal"' in empty_main
    assert "newProjectOpen: false" in empty_main
    assert '<section class="panel"' not in empty_main
    assert 'x-ref="projectNameInput"' in empty_main
    assert 'id="new-project-visibility"' in empty_main
    assert 'id="new-project-desc"' in empty_main
    assert 'id="cancel-new-project-btn"' in empty_main
    assert 'id="create-project-btn"' in empty_main
    assert '@keydown.escape.window="if (newProjectOpen) { closeNewProjectModal(); }"' in empty_main
    assert '@click.self="closeNewProjectModal()"' in empty_main

    # Empty projects list WITH active filter -> modal does NOT auto-open
    filtered_empty = await client.get("/projects?q=oscilloscope")
    assert filtered_empty.status_code == 200
    assert "newProjectOpen: false" in filtered_empty.text

    # 2. Create project via POST /projects -> populated GET /projects keeps modal closed by default, ?new=1 opens it
    created = await client.post(
        "/projects",
        data={
            "name": "Modal Bench Multimeter",
            "description": "Created from modal dialog",
            "visibility": "public",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    created_pid = int(created.headers["location"].split("?")[0].rsplit("/", 1)[1])

    pop_resp = await client.get("/projects")
    assert pop_resp.status_code == 200
    pop_html = pop_resp.text
    pop_main = pop_html[pop_html.index('class="projects-overview-shell"') : pop_html.index("</main>")]
    assert "Modal Bench Multimeter" in pop_main
    assert 'id="projects-table"' in pop_main
    assert "newProjectOpen: false" in pop_main
    assert '<section class="panel"' not in pop_main
    assert 'class="project-table-row"' in pop_main
    assert (
        f"@click=\"if (!window.getSelection()?.toString()) window.location.href = '/projects/{created_pid}'\""
        in pop_main
    )
    assert f'<a href="/projects/{created_pid}" class="project-row-title-link" @click.stop>' in pop_main

    explicit_new = await client.get("/projects?new=1")
    assert explicit_new.status_code == 200
    assert "newProjectOpen: true" in explicit_new.text

    err_resp = await client.get("/projects?error=invalid_visibility")
    assert err_resp.status_code == 200
    assert "newProjectOpen: true" in err_resp.text

    # 3. Read-only viewer role without project:use / project:create hides + New Project CTA & modal;
    #    custom role with project:create sees CTA & can POST /projects/create
    async with rbac_env["factory"]() as session:
        viewer_role = Role(
            name="project_viewer_only",
            description="Read-only project viewer",
            permissions=["item:read", "project:read_public"],
        )
        creator_role = Role(
            name="project_creator_custom",
            description="Custom project:create role",
            permissions=["item:read", "project:read", "project:create"],
        )
        session.add_all([viewer_role, creator_role])
        await session.flush()
        dave = User(
            username="dave_ro",
            display_name="Dave Viewer",
            role_id=viewer_role.id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        erin = User(
            username="erin_creator",
            display_name="Erin Creator",
            role_id=creator_role.id,
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
        )
        session.add_all([dave, erin])
        await session.commit()

    client.cookies.set("beaker_user", "dave_ro")
    ro_resp = await client.get("/projects?new=1")
    assert ro_resp.status_code == 200
    assert "Modal Bench Multimeter" in ro_resp.text
    assert 'id="open-new-project-modal-btn"' not in ro_resp.text
    assert 'id="new-project-modal"' not in ro_resp.text
    assert (await client.post("/projects", data={"name": "Nope"})).status_code == 403

    client.cookies.set("beaker_user", "erin_creator")
    creator_resp = await client.get("/projects")
    assert creator_resp.status_code == 200
    assert 'id="open-new-project-modal-btn"' in creator_resp.text
    assert 'id="new-project-modal"' in creator_resp.text
    c_post = await client.post(
        "/projects/create",
        data={"name": "Erin Logic Analyzer", "visibility": "private"},
        follow_redirects=False,
    )
    assert c_post.status_code == 303

    # 4. Verify modal and clickable-row design tokens in beaker.css
    css_text = (await client.get("/static/css/beaker.css")).text
    assert ".project-modal-dialog" in css_text
    assert "max-inline-size: 32rem;" in css_text
    assert "backdrop-filter: blur(6px);" in css_text
    assert ".project-table-row" in css_text
    assert "background-color: var(--bg-secondary);" in css_text
    assert ".project-table-row:hover .project-row-title-link" in css_text
    assert "color: var(--accent-primary);" in css_text


async def test_projects_full_bilingual_i18n_parity_en_and_de(rbac_env) -> None:
    import re

    from app.services.i18n_service import get_i18n_service

    get_i18n_service().reload()
    repo_root = Path(__file__).resolve().parents[1]
    en_data = json.loads((repo_root / "app" / "locales" / "en.json").read_text(encoding="utf-8"))
    de_data = json.loads((repo_root / "app" / "locales" / "de.json").read_text(encoding="utf-8"))

    en_proj: dict[str, str] = en_data["projects"]
    de_proj: dict[str, str] = de_data["projects"]

    # 1. Exact key set parity and placeholder parity between en.json and de.json
    assert set(en_proj.keys()) == set(de_proj.keys())
    placeholder_re = re.compile(r"\{[a-zA-Z0-9_]+\}")
    for key, en_val in en_proj.items():
        de_val = de_proj[key]
        assert isinstance(en_val, str) and en_val.strip(), f"Empty en.json projects.{key}"
        assert isinstance(de_val, str) and de_val.strip(), f"Empty de.json projects.{key}"
        assert set(placeholder_re.findall(en_val)) == set(
            placeholder_re.findall(de_val)
        ), f"Placeholder mismatch in projects.{key}: {en_val!r} vs {de_val!r}"

    client: AsyncClient = rbac_env["client"]
    item_id: int = rbac_env["item_id"]
    client.cookies.set("beaker_user", "alice")

    # Create a public project (with BOM line) and an empty private project to exercise all badges & states
    p1_resp = await client.post(
        "/projects/create",
        data={
            "name": "Bilingual Logic Probe",
            "description": "40MHz CMOS probe",
            "visibility": "public",
        },
        follow_redirects=False,
    )
    assert p1_resp.status_code == 303
    p1_id = int(p1_resp.headers["location"].split("?")[0].rsplit("/", 1)[1])

    await client.post(
        f"/projects/{p1_id}/bom/add",
        data={"item_ref": str(item_id), "required_quantity": "2", "notes": "U1"},
        follow_redirects=False,
    )

    p2_resp = await client.post(
        "/projects/create",
        data={"name": "Empty Draft Board", "visibility": "private"},
        follow_redirects=False,
    )
    assert p2_resp.status_code == 303
    p2_id = int(p2_resp.headers["location"].split("?")[0].rsplit("/", 1)[1])

    # 2. English view (`beaker_locale=en`) renders English strings and localized flash banners
    client.cookies.set("beaker_locale", "en")
    en_index = (await client.get("/projects?deleted=1")).text
    for expected_en in (
        "Projects &amp; BOMs",
        "New Project",
        "Project name",
        "Visibility",
        "Private",
        "Public",
        "Description",
        "BOM lines",
        "Availability",
        "No parts yet",
        "Project deleted.",
    ):
        assert expected_en in en_index, f"Missing EN index string: {expected_en}"

    en_detail = (await client.get(f"/projects/{p1_id}?saved=visibility_updated")).text
    for expected_en_detail in (
        "All projects",
        "Planning",
        "Public",
        "Owner",
        "Stock availability",
        "Bill of Materials",
        "Part (code or name)",
        "Required",
        "Designators / notes",
        "Add Part",
        "Checkout BOM",
        "Access &amp; Settings",
        "Access &amp; Collaborators",
        "Add people",
        "Manage access",
        "No collaborators added yet.",
        "Project settings",
        "Save Project",
        "Danger Zone",
        "Change project visibility",
        "This project is currently public.",
        "Delete project",
        "Permanently delete this project and its BOM. This cannot be undone.",
        "Project visibility updated.",
    ):
        assert expected_en_detail in en_detail, f"Missing EN detail string: {expected_en_detail}"

    # 3. German view (`beaker_locale=de`) renders full German UI & flash banners with zero leftover EN labels
    client.cookies.set("beaker_locale", "de")
    de_index_resp = await client.get("/projects?deleted=1")
    assert de_index_resp.status_code == 200
    de_index_full = de_index_resp.text
    de_index_main = de_index_full[
        de_index_full.index('class="projects-overview-shell"') : de_index_full.index("</main>")
    ]
    for expected_de in (
        "Projekte &amp; Stücklisten",
        "Neues Projekt",
        "Projektname",
        "Sichtbarkeit",
        "Privat",
        "Öffentlich",
        "Beschreibung",
        "Positionen",
        "Verfügbarkeit",
        "Noch keine Teile",
        "Projekt gelöscht.",
        "Planung",
        "Eigentümer",
    ):
        assert expected_de in de_index_main, f"Missing DE index string: {expected_de}"

    for forbidden_en_in_de_index in (
        "Projects &amp; BOMs",
        "New Project",
        "Create Project",
        "Project name",
        "BOM lines",
        "No parts yet",
        "Visibility (Sichtbarkeit)",
        ">Private<",
        ">Public<",
        ">Owner<",
        ">Editor<",
        ">Viewer<",
    ):
        assert (
            forbidden_en_in_de_index not in de_index_main
        ), f"Untranslated EN string leaked in DE /projects: {forbidden_en_in_de_index}"

    # Empty project name POST redirects to /projects?error=empty_name -> German error message
    empty_name_post = await client.post("/projects/create", data={"name": "   "}, follow_redirects=False)
    assert empty_name_post.status_code == 303
    assert "error=empty_name" in empty_name_post.headers["location"]
    de_err_page = (await client.get(empty_name_post.headers["location"])).text
    assert "Der Projektname darf nicht leer sein." in de_err_page
    assert "Project name must not be empty" not in de_err_page

    de_detail_full = (await client.get(f"/projects/{p1_id}?saved=visibility_updated")).text
    de_detail_main = de_detail_full[
        de_detail_full.index('class="project-detail-shell"') : de_detail_full.index("</main>")
    ]
    for expected_de_detail in (
        "Alle Projekte",
        "Planung",
        "Öffentlich",
        "Eigentümer",
        "Stücklisten-Positionen",
        "Bestandsverfügbarkeit",
        "Stückliste",
        "Bauteil (Code oder Name)",
        "Benötigt",
        "Referenzen / Notizen",
        "Bauteil hinzufügen",
        "Stückliste ausbuchen",
        "Zugriff &amp; Einstellungen",
        "Zugriff &amp; Mitwirkende",
        "Personen hinzufügen",
        "Zugriff verwalten",
        "Noch keine Mitwirkenden hinzugefügt.",
        "Projekteinstellungen",
        "Projekt speichern",
        "Gefahrenbereich",
        "Projektsichtbarkeit ändern",
        "Dieses Projekt ist derzeit öffentlich.",
        "Projekt löschen",
        "Dieses Projekt und seine Stückliste dauerhaft löschen. Dies kann nicht rückgängig gemacht werden.",
        "Projektsichtbarkeit aktualisiert.",
    ):
        assert (
            expected_de_detail in de_detail_main
        ), f"Missing DE detail string: {expected_de_detail}"

    for forbidden_en_in_de_detail in (
        "All projects",
        "Stock availability",
        "Bill of Materials",
        "Bill of materials",
        "This BOM is empty",
        "Part (code or name)",
        "Designators / notes",
        "Add Part",
        "Checkout BOM",
        "Check Out Project",
        "Access &amp; Settings",
        "Access &amp; Collaborators",
        "Add people",
        "Manage access",
        "No collaborators added yet.",
        "Project settings",
        "Save Project",
        "Danger Zone",
        "Change project visibility",
        "This project is currently public.",
        "This project is currently private.",
        "Delete project",
        "Permanently delete this project and its BOM.",
        "Project visibility updated.",
        ">Owner<",
        ">Editor<",
        ">Viewer<",
        ">Public<",
        ">Private<",
    ):
        assert (
            forbidden_en_in_de_detail not in de_detail_main
        ), f"Untranslated EN string leaked in DE /projects/{{id}}: {forbidden_en_in_de_detail}"

    # Empty BOM state in German on p2_id + window.BEAKER_I18N dictionary check
    de_empty_bom = (await client.get(f"/projects/{p2_id}")).text
    assert "Diese Stückliste ist leer" in de_empty_bom
    assert "Noch keine Teile" in de_empty_bom
    assert '"checkout_btn": "Stückliste ausbuchen"' in de_empty_bom or '"checkout_btn":"Stückliste ausbuchen"' in de_empty_bom
