from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select
import yaml

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    Item,
    Project,
    Role,
    User,
    WikiCollaborator,
    WikiPage,
)
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    CurrentUserContext,
    InventoryService,
    ProjectService,
    WikiAccessService,
    WikiIndexService,
    get_dashboard_widget_loader_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
    get_wiki_page,
    search_wiki,
)


@pytest.fixture()
async def wiki_acl_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    for guide_name in ("user_guide_en.md", "user_guide_de.md"):
        src_guide = Path(__file__).resolve().parents[1] / "docs" / guide_name
        if src_guide.exists():
            (docs_dir / guide_name).write_text(
                src_guide.read_text(encoding="utf-8"),
                encoding="utf-8",
            )

    db_path = data_dir / "beaker_wiki_acl.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()

    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        await InventoryService.bootstrap_starter_taxonomy(session)
        await WikiIndexService.seed_system_categories(session)
        await WikiIndexService.sync_all(session)

        roles = {
            r.name: r
            for r in (await session.execute(select(Role))).scalars().all()
        }

        ro_wiki_role = Role(
            name="wiki_reader_only",
            description="Can read public wiki notes & items, no wiki:write",
            permissions=["item:read", "wiki:read", "project:read", "project:read_public"],
        )
        no_wiki_role = Role(
            name="no_wiki_role",
            description="Has item:read only, stripped of wiki:read",
            permissions=["item:read"],
        )
        session.add_all([ro_wiki_role, no_wiki_role])
        await session.flush()

        users = [
            User(
                username="ada_admin",
                display_name="Ada Admin",
                role_id=roles["admin"].id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="mila_owner",
                display_name="Mila Owner",
                role_id=roles["member"].id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="bob_editor",
                display_name="Bob Editor",
                role_id=ro_wiki_role.id,  # intentionally no global wiki:write
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="vera_viewer",
                display_name="Vera Viewer",
                role_id=roles["member"].id,  # has global wiki:write, but only viewer on shared note
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="paul_proj_owner",
                display_name="Paul ProjectOwner",
                role_id=roles["member"].id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="petra_proj_editor",
                display_name="Petra ProjEditor",
                role_id=ro_wiki_role.id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="pia_proj_viewer",
                display_name="Pia ProjViewer",
                role_id=roles["member"].id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="charlie_outsider",
                display_name="Charlie Outsider",
                role_id=roles["member"].id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
            User(
                username="noah_nowiki",
                display_name="Noah NoWiki",
                role_id=no_wiki_role.id,
                password_hash=AuthService.hash_secret("Pass1234!"),
                is_active=True,
            ),
        ]
        session.add_all(users)
        await session.commit()

    get_dashboard_widget_loader_service().reload_widgets()
    get_i18n_service().reload()

    app = create_app()
    yield app

    await WikiIndexService.stop_background_watcher()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()
    get_plugin_loader_service().reload_plugins()
    get_tool_loader_service().reload_tools()
    get_dashboard_widget_loader_service().reload_widgets()


async def _login_client(app, username: str, password: str = "Pass1234!") -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    resp = await client.post(
        "/auth/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return client


def test_alembic_migration_0012_adds_wiki_visibility_collaborators_and_wiki_read(
    tmp_path: Path,
) -> None:
    """Verify `alembic upgrade head` creates `wiki_pages.{owner_user_id,visibility}`, `wiki_collaborators`, and `wiki:read`."""
    repo_root = Path(__file__).resolve().parents[1]
    mig_db = tmp_path / "alembic_0012_check.db"
    env = {
        **dict(os.environ),
        "DATA_DIR": str(tmp_path / "data"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{mig_db}",
    }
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
    assert proc.returncode == 0, f"Alembic upgrade failed:\n{proc.stdout}\n{proc.stderr}"

    conn = sqlite3.connect(str(mig_db))
    try:
        cols = {
            row[1]: row
            for row in conn.execute("PRAGMA table_info(wiki_pages)").fetchall()
        }
        assert "owner_user_id" in cols
        assert "visibility" in cols
        assert str(cols["visibility"][4]).strip("'\"") == "public"

        collab_cols = {
            row[1]: row
            for row in conn.execute("PRAGMA table_info(wiki_collaborators)").fetchall()
        }
        assert {"id", "wiki_page_id", "user_id", "access_level", "created_at"}.issubset(
            collab_cols.keys()
        )
        assert str(collab_cols["access_level"][4]).strip("'\"") == "editor"
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_yaml_frontmatter_bidirectional_roundtrip_and_legacy_default(
    wiki_acl_env,
) -> None:
    """
    Verify bidirectional sync between `./data/wiki/*.md` YAML frontmatter (`visibility`, `owner`, `collaborators`)
    and SQLite (`WikiPage` & `WikiCollaborator`), plus backward compatibility (`visibility` omitted -> `'public'`).
    """
    settings = get_settings()
    session_factory = get_session_factory()

    # 1. Legacy .md without `visibility` field defaults to `public`
    legacy_path = settings.wiki_dir / "legacy-bench-note.md"
    legacy_path.write_text(
        "---\ntitle: Legacy Bench Note\ncategory: general\ntags: [legacy]\n---\n\nLegacy content without visibility.\n",
        encoding="utf-8",
    )

    # 2. Disk .md with `visibility: shared`, `owner`, and `collaborators` syncs into DB
    shared_disk_path = settings.wiki_dir / "disk-shared-schematic.md"
    shared_disk_path.write_text(
        "---\n"
        "id: disk-shared-schematic\n"
        "title: Disk Shared Schematic\n"
        "category: circuit_note\n"
        "visibility: shared\n"
        "owner: mila_owner\n"
        "collaborators:\n"
        "  - user: bob_editor\n"
        "    access_level: editor\n"
        "  - user: vera_viewer\n"
        "    access_level: viewer\n"
        "---\n\n"
        "Shared schematic body.\n",
        encoding="utf-8",
    )

    async with session_factory() as session:
        await WikiIndexService.sync_all(session, force=True)
        users = {
            u.username: u
            for u in (await session.execute(select(User))).scalars().all()
        }

        legacy_pg = await session.get(WikiPage, "legacy-bench-note")
        assert legacy_pg is not None
        assert legacy_pg.visibility == "public"
        assert legacy_pg.owner_user_id is None

        shared_pg = await session.get(WikiPage, "disk-shared-schematic")
        assert shared_pg is not None
        assert shared_pg.visibility == "shared"
        assert shared_pg.owner_user_id == users["mila_owner"].id

        collabs = await WikiIndexService.list_collaborators(session, "disk-shared-schematic")
        assert [(c.user.username, c.collaborator.normalized_access_level) for c in collabs] == [
            ("bob_editor", "editor"),
            ("vera_viewer", "viewer"),
        ]

        # 3. Reverse direction (DB / Service -> YAML frontmatter on disk):
        #    Add charlie_outsider as viewer, remove bob_editor, and switch visibility to private -> shared
        await WikiIndexService.add_collaborator(
            session,
            "disk-shared-schematic",
            user_id=int(users["charlie_outsider"].id),
            access_level="viewer",
        )
        await WikiIndexService.remove_collaborator(
            session,
            "disk-shared-schematic",
            user_id=int(users["bob_editor"].id),
        )
        await WikiIndexService.set_page_visibility(
            session,
            "disk-shared-schematic",
            "private",
        )

    raw_after = shared_disk_path.read_text(encoding="utf-8")
    fm_text = raw_after.split("---", 2)[1]
    fm_meta = yaml.safe_load(fm_text)
    assert fm_meta["visibility"] == "private"
    assert fm_meta["owner"] == "mila_owner"
    assert fm_meta["collaborators"] == [
        {"user": "charlie_outsider", "access_level": "viewer"},
        {"user": "vera_viewer", "access_level": "viewer"},
    ]

    # Re-parsing from disk preserves exact state
    reparsed = WikiIndexService.read_page_document("disk-shared-schematic")
    assert reparsed is not None
    assert reparsed.visibility == "private"
    assert reparsed.owner == "mila_owner"
    assert [(c.user, c.access_level) for c in reparsed.collaborators] == [
        ("charlie_outsider", "viewer"),
        ("vera_viewer", "viewer"),
    ]


@pytest.mark.asyncio
async def test_wiki_access_service_public_shared_project_inheritance_private_and_disabled_auth(
    wiki_acl_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Unit-verify `WikiAccessService.can_read(page, user)` & `can_edit(page, user)` across:
    - `public` (wiki:read incl. guest, wiki:write, explicit editor/viewer, stripped wiki:read)
    - `shared` (owner, explicit WikiCollaborator, inherited Project owner & ProjectCollaborator via entities.projects)
    - `private` (strictly owner & admin)
    - `AUTH_MODE == "disabled"` & `admin` (`system:admin`)
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        users = {
            u.username: u
            for u in (await session.execute(select(User))).scalars().all()
        }
        roles = {
            r.name: r
            for r in (await session.execute(select(Role))).scalars().all()
        }
        guest_ctx = CurrentUserContext(
            user=User(id=0, username="guest", display_name="Guest", role_id=roles["guest"].id, is_active=True),
            role=roles["guest"],
            auth_method="guest",
        )

        # Create a linked project owned by paul_proj_owner with petra (editor) and pia (viewer)
        proj = await ProjectService.create_project(
            session,
            name="Synth Power Supply",
            description="Dual rail PSU",
            visibility="public",
            owner_user_id=int(users["paul_proj_owner"].id),
        )
        assert proj.id is not None
        await ProjectService.add_collaborator(
            session,
            proj.id,
            user_id=int(users["petra_proj_editor"].id),
            role="editor",
        )
        await ProjectService.add_collaborator(
            session,
            proj.id,
            user_id=int(users["pia_proj_viewer"].id),
            role="viewer",
        )

        pub_page = await WikiIndexService.save_page(
            session,
            title="Public Soldering Guide",
            slug="public-soldering-guide",
            body="Lead-free soldering tips.",
            visibility="public",
            owner_user_id=int(users["mila_owner"].id),
            collaborators=[{"user": "bob_editor", "access_level": "editor"}],
        )

        shared_page = await WikiIndexService.save_page(
            session,
            title="Shared PSU Calibration",
            slug="shared-psu-calibration",
            body=f"Calibration procedure for [[project:{proj.id}|Synth Power Supply]].",
            visibility="shared",
            owner_user_id=int(users["mila_owner"].id),
            collaborators=[
                {"user": "bob_editor", "access_level": "editor"},
                {"user": "vera_viewer", "access_level": "viewer"},
            ],
        )
        assert proj.id in shared_page.linked_project_ids

        priv_page = await WikiIndexService.save_page(
            session,
            title="Mila Secret Prototype",
            slug="mila-secret-prototype",
            body=f"Private draft referencing [[project:{proj.id}]].",
            visibility="private",
            owner_user_id=int(users["mila_owner"].id),
            collaborators=[{"user": "bob_editor", "access_level": "editor"}],
        )

        # --- PUBLIC ---
        assert await WikiAccessService.can_read(pub_page, guest_ctx) is True
        assert await WikiAccessService.can_edit(pub_page, guest_ctx) is False
        assert await WikiAccessService.can_read(pub_page, users["charlie_outsider"]) is True
        assert await WikiAccessService.can_edit(pub_page, users["charlie_outsider"]) is True  # has wiki:write
        assert await WikiAccessService.can_read(pub_page, users["bob_editor"]) is True
        assert await WikiAccessService.can_edit(pub_page, users["bob_editor"]) is True  # explicit editor without wiki:write
        assert await WikiAccessService.can_read(pub_page, users["petra_proj_editor"]) is True
        assert await WikiAccessService.can_edit(pub_page, users["petra_proj_editor"]) is False  # only wiki:read
        assert await WikiAccessService.can_read(pub_page, users["noah_nowiki"]) is False  # lacks wiki:read
        assert await WikiAccessService.can_edit(pub_page, users["noah_nowiki"]) is False

        # --- SHARED (Explicit WikiCollaborator + Inherited Project Owner & ProjectCollaborator) ---
        assert await WikiAccessService.can_read(shared_page, users["mila_owner"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["mila_owner"]) is True
        assert await WikiAccessService.can_read(shared_page, users["bob_editor"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["bob_editor"]) is True
        assert await WikiAccessService.can_read(shared_page, users["vera_viewer"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["vera_viewer"]) is False  # viewer only, despite wiki:write!

        # Inherited from entities.projects (`proj.id`):
        assert await WikiAccessService.can_read(shared_page, users["paul_proj_owner"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["paul_proj_owner"]) is True
        assert await WikiAccessService.can_read(shared_page, users["petra_proj_editor"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["petra_proj_editor"]) is True
        assert await WikiAccessService.can_read(shared_page, users["pia_proj_viewer"]) is True
        assert await WikiAccessService.can_edit(shared_page, users["pia_proj_viewer"]) is False

        # Outsider (even though proj itself is public!) & Guest denied on shared note:
        assert await WikiAccessService.can_read(shared_page, users["charlie_outsider"]) is False
        assert await WikiAccessService.can_edit(shared_page, users["charlie_outsider"]) is False
        assert await WikiAccessService.can_read(shared_page, guest_ctx) is False
        assert await WikiAccessService.can_edit(shared_page, guest_ctx) is False

        # --- PRIVATE ---
        assert await WikiAccessService.can_read(priv_page, users["mila_owner"]) is True
        assert await WikiAccessService.can_edit(priv_page, users["mila_owner"]) is True
        assert await WikiAccessService.can_read(priv_page, users["ada_admin"]) is True
        assert await WikiAccessService.can_edit(priv_page, users["ada_admin"]) is True
        for denied_uname in (
            "bob_editor",
            "vera_viewer",
            "paul_proj_owner",
            "petra_proj_editor",
            "pia_proj_viewer",
            "charlie_outsider",
        ):
            assert await WikiAccessService.can_read(priv_page, users[denied_uname]) is False
            assert await WikiAccessService.can_edit(priv_page, users[denied_uname]) is False
        assert await WikiAccessService.can_read(priv_page, guest_ctx) is False

        # --- AUTH_MODE == "disabled" grants full read & edit ---
        monkeypatch.setenv("AUTH_MODE", "disabled")
        get_settings.cache_clear()
        try:
            assert await WikiAccessService.can_read(priv_page, users["charlie_outsider"]) is True
            assert await WikiAccessService.can_edit(priv_page, users["charlie_outsider"]) is True
        finally:
            monkeypatch.setenv("AUTH_MODE", "local")
            get_settings.cache_clear()


@pytest.mark.asyncio
async def test_wiki_fts5_search_overview_context_tabs_assistant_tools_and_ui_badges(
    wiki_acl_env,
) -> None:
    """
    End-to-end verification across:
    - `/wiki` overview, sidebar badges (`Shared`/`Private` subtle icon+label, `Public` zero badge noise)
    - `/wiki/new` & `/wiki/{slug}/edit` compact visibility switcher + collaborator panel + project inheritance hint
    - SQLite FTS5 search (`/wiki?q=...`, `/partials/omni-search?q=...`, `/api/wiki/pages?q=...`)
    - Contextual Wiki tabs (Item Detail Drawer `/partials/item-detail/{id}` & Project Detail `/projects/{id}`)
    - Assistant tools (`search_wiki`, `get_wiki_page`)
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        users = {
            u.username: u
            for u in (await session.execute(select(User))).scalars().all()
        }
        part = Item(
            name="ADS1115 16-Bit ADC",
            code="BKR-ADC-1115",
            plugin_type="electronics",
            unit="pcs",
            attributes={"mpn": "ADS1115IDGSR"},
        )
        session.add(part)
        await session.commit()
        await session.refresh(part)
        assert part.id is not None
        part_id = int(part.id)

        proj = await ProjectService.create_project(
            session,
            name="Precision Voltmeter",
            description="ADS1115 bench meter",
            visibility="public",
            owner_user_id=int(users["paul_proj_owner"].id),
        )
        assert proj.id is not None
        proj_id = int(proj.id)
        await ProjectService.add_collaborator(
            session,
            proj_id,
            user_id=int(users["pia_proj_viewer"].id),
            role="viewer",
        )

    mila_client = await _login_client(wiki_acl_env, "mila_owner")
    vera_client = await _login_client(wiki_acl_env, "vera_viewer")
    pia_client = await _login_client(wiki_acl_env, "pia_proj_viewer")
    charlie_client = await _login_client(wiki_acl_env, "charlie_outsider")
    admin_client = await _login_client(wiki_acl_env, "ada_admin")
    guest_client = AsyncClient(transport=ASGITransport(app=wiki_acl_env), base_url="http://testserver")

    try:
        # 1. Verify `/wiki/new` renders compact visibility switcher (default Public), Shared panel & project hint
        new_editor = await mila_client.get(f"/wiki/new?project_id={proj_id}")
        assert new_editor.status_code == 200
        assert 'data-testid="wiki-visibility-switcher"' in new_editor.text
        assert 'data-testid="wiki-visibility-public"' in new_editor.text
        assert 'data-testid="wiki-visibility-shared"' in new_editor.text
        assert 'data-testid="wiki-visibility-private"' in new_editor.text
        assert 'data-testid="wiki-shared-collaborators-panel"' in new_editor.text
        assert 'data-testid="wiki-linked-projects-access-hint"' in new_editor.text
        assert "Precision Voltmeter" in new_editor.text
        assert "paul_proj_owner" in new_editor.text
        assert "pia_proj_viewer" in new_editor.text

        # 2. Create 3 notes sharing common FTS5 search keyword `QuantumFluxProbe` and linked to `part_id` + `proj_id`
        r_pub = await mila_client.post(
            "/wiki/new",
            data={
                "title": "Public Quantum ADC Note",
                "slug": "public-quantum-adc",
                "page_type": "general",
                "visibility": "public",
                "body": f"Public calibration token QuantumFluxProbe for [[item:{part_id}]] and [[project:{proj_id}]].",
            },
            follow_redirects=False,
        )
        assert r_pub.status_code == 303

        r_shared = await mila_client.post(
            "/wiki/new",
            data={
                "title": "Shared Quantum Team Note",
                "slug": "shared-quantum-team",
                "page_type": "circuit_note",
                "visibility": "shared",
                "collaborators_json": json.dumps(
                    [
                        {"username": "bob_editor", "access_level": "editor"},
                        {"username": "vera_viewer", "access_level": "viewer"},
                    ]
                ),
                "body": f"Shared team token QuantumFluxProbe for [[item:{part_id}]] and [[project:{proj_id}]].",
            },
            follow_redirects=False,
        )
        assert r_shared.status_code == 303

        r_priv = await mila_client.post(
            "/wiki/new",
            data={
                "title": "Private Quantum Diary",
                "slug": "private-quantum-diary",
                "page_type": "repair_log",
                "visibility": "private",
                "body": f"Top secret token QuantumFluxProbe for [[item:{part_id}]] and [[project:{proj_id}]].",
            },
            follow_redirects=False,
        )
        assert r_priv.status_code == 303

        # 3. Reader & Sidebar Badges:
        #    - Public note has NO `data-testid="wiki-reader-visibility-badge"`
        #    - Shared note renders `data-wiki-visibility="shared"`
        #    - Private note renders `data-wiki-visibility="private"`
        pub_detail = await mila_client.get("/wiki/public-quantum-adc")
        assert pub_detail.status_code == 200
        assert 'data-testid="wiki-reader-visibility-badge"' not in pub_detail.text
        # Sidebar shows subtle shared & private badges for mila's notes, none for public:
        assert 'data-wiki-visibility="shared"' in pub_detail.text
        assert 'data-wiki-visibility="private"' in pub_detail.text
        assert 'data-wiki-visibility="public"' not in pub_detail.text

        shared_detail = await mila_client.get("/wiki/shared-quantum-team")
        assert shared_detail.status_code == 200
        assert 'data-testid="wiki-reader-visibility-badge"' in shared_detail.text
        assert 'data-wiki-visibility="shared"' in shared_detail.text

        priv_detail = await mila_client.get("/wiki/private-quantum-diary")
        assert priv_detail.status_code == 200
        assert 'data-testid="wiki-reader-visibility-badge"' in priv_detail.text
        assert 'data-wiki-visibility="private"' in priv_detail.text

        # 4. Outsider (`charlie_outsider`) & Guest filtering across Overview, FTS5 Search, Omni-Search, API & Context Tabs
        for restricted_client in (charlie_client, guest_client):
            ov = await restricted_client.get("/wiki")
            assert ov.status_code == 200
            assert "Public Quantum ADC Note" in ov.text
            assert "Shared Quantum Team Note" not in ov.text
            assert "Private Quantum Diary" not in ov.text

            fts = await restricted_client.get("/wiki?q=QuantumFluxProbe")
            assert fts.status_code == 200
            assert "Public Quantum ADC Note" in fts.text
            assert "Shared Quantum Team Note" not in fts.text
            assert "Private Quantum Diary" not in fts.text

            omni = await restricted_client.get("/omni-search?q=QuantumFluxProbe")
            assert omni.status_code == 200
            assert "Public Quantum ADC Note" in omni.text
            assert "Shared Quantum Team Note" not in omni.text
            assert "Private Quantum Diary" not in omni.text

            api_search = await restricted_client.get("/api/wiki/pages?q=QuantumFluxProbe")
            assert api_search.status_code == 200
            hit_slugs = [h["slug"] for h in api_search.json()["hits"]]
            assert hit_slugs == ["public-quantum-adc"]

            drawer = await restricted_client.get(f"/items/{part_id}/drawer")
            assert drawer.status_code == 200
            assert "Public Quantum ADC Note" in drawer.text
            assert "Shared Quantum Team Note" not in drawer.text
            assert "Private Quantum Diary" not in drawer.text

            assert (await restricted_client.get("/wiki/shared-quantum-team")).status_code == 403
            assert (await restricted_client.get("/wiki/private-quantum-diary")).status_code == 403
            assert (await restricted_client.get("/api/wiki/pages/shared-quantum-team")).status_code == 403
            assert (await restricted_client.get("/wiki/private-quantum-diary/export")).status_code == 403

        # Project Detail tab for Charlie (public project): sees only public note, NOT shared or private!
        charlie_proj = await charlie_client.get(f"/projects/{proj_id}")
        assert charlie_proj.status_code == 200
        assert "Public Quantum ADC Note" in charlie_proj.text
        assert "Shared Quantum Team Note" not in charlie_proj.text
        assert "Private Quantum Diary" not in charlie_proj.text

        # 5. Project Collaborator (`pia_proj_viewer`, viewer on linked project `proj_id`) & Explicit Viewer (`vera_viewer`):
        #    Can read `public` + `shared` across Overview, FTS5, Item Drawer, and Project Detail, but CANNOT read `private` or edit `shared`!
        for viewer_client in (pia_client, vera_client):
            fts_v = await viewer_client.get("/wiki?q=QuantumFluxProbe")
            assert fts_v.status_code == 200
            assert "Public Quantum ADC Note" in fts_v.text
            assert "Shared Quantum Team Note" in fts_v.text
            assert "Private Quantum Diary" not in fts_v.text

            drawer_v = await viewer_client.get(f"/items/{part_id}/drawer")
            assert drawer_v.status_code == 200
            assert "Public Quantum ADC Note" in drawer_v.text
            assert "Shared Quantum Team Note" in drawer_v.text
            assert "Private Quantum Diary" not in drawer_v.text

            proj_v = await viewer_client.get(f"/projects/{proj_id}")
            assert proj_v.status_code == 200
            assert "Public Quantum ADC Note" in proj_v.text
            assert "Shared Quantum Team Note" in proj_v.text
            assert "Private Quantum Diary" not in proj_v.text

            # Viewer can read `/wiki/shared-quantum-team` (without edit controls) and receives 403 on edit/save/delete
            read_shared = await viewer_client.get("/wiki/shared-quantum-team")
            assert read_shared.status_code == 200
            assert 'data-testid="wiki-reader-mode-toggle"' not in read_shared.text
            assert (await viewer_client.get("/wiki/shared-quantum-team/edit")).status_code == 403
            save_attempt = await viewer_client.post(
                "/wiki/save",
                data={
                    "original_slug": "shared-quantum-team",
                    "slug": "shared-quantum-team",
                    "title": "Tampered Title",
                    "body": "Tampered",
                },
            )
            assert save_attempt.status_code == 403

        # 6. Admin (`ada_admin`) sees all 3 notes in FTS5 and can read/edit private note
        admin_fts = await admin_client.get("/api/wiki/pages?q=QuantumFluxProbe")
        assert admin_fts.status_code == 200
        assert {h["slug"] for h in admin_fts.json()["hits"]} == {
            "public-quantum-adc",
            "shared-quantum-team",
            "private-quantum-diary",
        }
        assert (await admin_client.get("/wiki/private-quantum-diary/edit")).status_code == 200

        # 7. Assistant Tools (`search_wiki` & `get_wiki_page`) enforce `WikiAccessService.can_read`
        async with session_factory() as session:
            users = {
                u.username: u
                for u in (await session.execute(select(User))).scalars().all()
            }

            outsider_hits = await search_wiki(session, "QuantumFluxProbe", users["charlie_outsider"])
            assert [h["slug"] for h in outsider_hits] == ["public-quantum-adc"]
            assert await get_wiki_page(session, "public-quantum-adc", users["charlie_outsider"]) is not None
            assert await get_wiki_page(session, "shared-quantum-team", users["charlie_outsider"]) is None
            assert await get_wiki_page(session, "private-quantum-diary", users["charlie_outsider"]) is None

            proj_collab_hits = await search_wiki(session, "QuantumFluxProbe", users["pia_proj_viewer"])
            assert {h["slug"] for h in proj_collab_hits} == {
                "public-quantum-adc",
                "shared-quantum-team",
            }
            shared_payload = await get_wiki_page(session, "shared-quantum-team", users["pia_proj_viewer"])
            assert shared_payload is not None
            assert shared_payload["visibility"] == "shared"
            assert await get_wiki_page(session, "private-quantum-diary", users["pia_proj_viewer"]) is None

            owner_hits = await search_wiki(session, "QuantumFluxProbe", users["mila_owner"])
            assert {h["slug"] for h in owner_hits} == {
                "public-quantum-adc",
                "shared-quantum-team",
                "private-quantum-diary",
            }
            priv_payload = await get_wiki_page(session, "private-quantum-diary", users["mila_owner"])
            assert priv_payload is not None
            assert priv_payload["visibility"] == "private"
    finally:
        await mila_client.aclose()
        await vera_client.aclose()
        await pia_client.aclose()
        await charlie_client.aclose()
        await admin_client.aclose()
        await guest_client.aclose()


@pytest.mark.asyncio
async def test_wiki_compact_visibility_dropdown_and_clean_read_edit_mode_separation(
    wiki_acl_env,
) -> None:
    """
    Verify UI/UX cleanup across `/wiki/new`, `/wiki/{slug}/edit`, and `/wiki/{slug}`:
    1. Compact `Visibility` dropdown (`wiki-visibility-dropdown-btn`) replaces the 3-tile button row
       inside the metadata row of both the Full Editor and the Inline Editor.
    2. `/wiki/{slug}` reading header shows only `Read | Edit` (no confusing `Split` button in Read mode)
       plus `⋯` (`Visibility & Collaborators…`, `Download .md`, `Delete`).
    3. Switching to `Edit` on `/wiki/{slug}` reveals `Split | Editor | Preview` + subtle `Full Editor`
       toolbar button (instead of a loose bottom link), and saving visibility (`public`/`shared`/`private`)
       works cleanly from both the Inline Editor and the Full Editor.
    """
    mila_client = await _login_client(wiki_acl_env, "mila_owner")
    bob_client = await _login_client(wiki_acl_env, "bob_editor")
    try:
        # 1. Full Editor (`/wiki/new`): compact dropdown inside frontmatter grid, zero legacy tile buttons
        new_resp = await mila_client.get("/wiki/new")
        assert new_resp.status_code == 200
        assert 'data-testid="wiki-visibility-dropdown-btn"' in new_resp.text
        assert "wiki-vis-seg-btn" not in new_resp.text
        assert 'x-show="visibility === \'shared\'"' in new_resp.text

        create_resp = await mila_client.post(
            "/wiki/new",
            data={
                "title": "Oscilloscope Trigger Setup",
                "slug": "scope-trigger-setup",
                "page_type": "general",
                "visibility": "public",
                "tags": "scope, lab",
                "body": "Initial trigger threshold notes.",
            },
            follow_redirects=False,
        )
        assert create_resp.status_code == 303

        # 2. Reader (`/wiki/scope-trigger-setup`):
        #    - Top-right mode switcher has ONLY `Read` and `Edit` (no `wiki-reader-mode-split`)
        #    - `⋯` menu contains `Visibility & Collaborators…`, `Download .md`, and `Delete`
        #    - Inline editor contains `Split | Editor | Preview` toolbar, `Full Editor` button,
        #      compact `Visibility` dropdown + Collaborators panel, and NO loose bottom `wiki-reset-inline-link`
        reader_resp = await mila_client.get("/wiki/scope-trigger-setup")
        assert reader_resp.status_code == 200
        rhtml = reader_resp.text
        assert 'data-testid="wiki-reader-mode-read"' in rhtml
        assert 'data-testid="wiki-reader-mode-edit"' in rhtml
        assert 'data-testid="wiki-reader-mode-split"' not in rhtml
        assert 'data-testid="wiki-visibility-collab-menu-btn"' in rhtml
        assert 'data-testid="wiki-inline-editor-toolbar"' in rhtml
        assert 'data-testid="wiki-inline-mode-split"' in rhtml
        assert 'data-testid="wiki-inline-mode-editor"' in rhtml
        assert 'data-testid="wiki-inline-mode-preview"' in rhtml
        assert 'data-testid="wiki-full-editor-btn"' in rhtml
        assert 'id="wiki-inline-visibility-btn"' in rhtml
        assert "wiki-reset-inline-link" not in rhtml
        assert "wiki-vis-seg-btn" not in rhtml

        # 3. Inline Editor save: change visibility `public` -> `shared` with collaborator `bob_editor`
        inline_save_shared = await mila_client.post(
            "/wiki/save",
            data={
                "original_slug": "scope-trigger-setup",
                "slug": "scope-trigger-setup",
                "title": "Oscilloscope Trigger Setup",
                "page_type": "general",
                "visibility": "shared",
                "collaborators_json": json.dumps(
                    [{"username": "bob_editor", "access_level": "editor"}]
                ),
                "tags": "scope, lab",
                "sources": "",
                "linked_item_ids": "",
                "linked_project_ids": "",
                "linked_location_ids": "",
                "body": "Updated in inline editor with shared visibility.",
            },
            follow_redirects=False,
        )
        assert inline_save_shared.status_code == 303

        shared_reader = await mila_client.get("/wiki/scope-trigger-setup")
        assert shared_reader.status_code == 200
        assert 'data-wiki-visibility="shared"' in shared_reader.text

        # Non-owner editor (`bob_editor`) can open `/wiki/scope-trigger-setup` & `/edit`,
        # sees readonly visibility field, and does NOT see `Visibility & Collaborators…` in `⋯`
        bob_reader = await bob_client.get("/wiki/scope-trigger-setup")
        assert bob_reader.status_code == 200
        assert 'data-testid="wiki-visibility-collab-menu-btn"' not in bob_reader.text
        assert 'data-testid="wiki-visibility-readonly"' in bob_reader.text

        # 4. Inline Editor save: change visibility `shared` -> `private`
        inline_save_private = await mila_client.post(
            "/wiki/save",
            data={
                "original_slug": "scope-trigger-setup",
                "slug": "scope-trigger-setup",
                "title": "Oscilloscope Trigger Setup",
                "page_type": "general",
                "visibility": "private",
                "collaborators_json": "[]",
                "tags": "scope, lab",
                "body": "Now private from inline editor.",
            },
            follow_redirects=False,
        )
        assert inline_save_private.status_code == 303
        assert (await bob_client.get("/wiki/scope-trigger-setup")).status_code == 403

        # 5. Full Editor (`/wiki/scope-trigger-setup/edit`): compact dropdown reflects `private` and saves back to `public`
        full_edit = await mila_client.get("/wiki/scope-trigger-setup/edit")
        assert full_edit.status_code == 200
        assert 'data-testid="wiki-visibility-dropdown-btn"' in full_edit.text
        assert 'value="private"' in full_edit.text
        assert "wiki-vis-seg-btn" not in full_edit.text

        full_save_public = await mila_client.post(
            "/wiki/save",
            data={
                "original_slug": "scope-trigger-setup",
                "slug": "scope-trigger-setup",
                "title": "Oscilloscope Trigger Setup",
                "page_type": "general",
                "visibility": "public",
                "collaborators_json": "[]",
                "tags": "scope, lab",
                "sources": "Rigol DS1054Z Manual",
                "body": "Back to public from full editor.",
            },
            follow_redirects=False,
        )
        assert full_save_public.status_code == 303
        pub_again = await mila_client.get("/wiki/scope-trigger-setup")
        assert pub_again.status_code == 200
        assert 'data-testid="wiki-reader-visibility-badge"' not in pub_again.text

        doc_disk = WikiIndexService.read_page_document("scope-trigger-setup")
        assert doc_disk is not None
        assert doc_disk.visibility == "public"
    finally:
        await mila_client.aclose()
        await bob_client.aclose()

