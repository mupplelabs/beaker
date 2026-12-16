from __future__ import annotations

from pathlib import Path
import subprocess
import sys

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Role, User, WikiCategory, WikiPage
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    WikiIndexService,
    get_dashboard_widget_loader_service,
    get_i18n_service,
    get_plugin_loader_service,
    get_tool_loader_service,
)


@pytest.fixture()
async def wiki_cat_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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

    db_path = data_dir / "beaker_wiki_categories.db"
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
        member_user = User(
            username="mila_member",
            display_name="Mila Member",
            role_id=roles["member"].id,
            password_hash=AuthService.hash_secret("MemberPass123"),
            is_active=True,
        )
        maintainer_user = User(
            username="max_maint",
            display_name="Max Maintainer",
            role_id=roles["maintainer"].id,
            password_hash=AuthService.hash_secret("MaintPass123"),
            is_active=True,
        )
        admin_user = User(
            username="ada_admin",
            display_name="Ada Admin",
            role_id=roles["admin"].id,
            password_hash=AuthService.hash_secret("AdminPass123"),
            is_active=True,
        )
        readonly_role = Role(
            name="auditor_ro",
            description="Read-only auditor without wiki:write or wiki:manage_categories",
            permissions=["item:read"],
        )
        session.add(readonly_role)
        await session.flush()
        assert readonly_role.id is not None
        auditor_user = User(
            username="otto_auditor",
            display_name="Otto Auditor",
            role_id=readonly_role.id,
            password_hash=AuthService.hash_secret("AuditorPass123"),
            is_active=True,
        )
        session.add_all([member_user, maintainer_user, admin_user, auditor_user])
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
    get_i18n_service().reload()


def test_alembic_migration_0011_seeds_5_system_wiki_categories(tmp_path: Path) -> None:
    """Running `alembic upgrade head` on a fresh SQLite DB creates `wiki_categories` and seeds all 5 system categories."""
    repo_root = Path(__file__).resolve().parents[1]
    mig_db = tmp_path / "alembic_0011_check.db"
    env = {
        **dict(__import__("os").environ),
        "DATA_DIR": str(tmp_path / "data"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{mig_db}",
    }
    alembic_exe = Path(sys.executable).parent / "alembic"
    cmd = [str(alembic_exe), "upgrade", "head"] if alembic_exe.exists() else [sys.executable, "-m", "alembic", "upgrade", "head"]
    proc = subprocess.run(cmd, cwd=str(repo_root), env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Alembic upgrade failed:\n{proc.stdout}\n{proc.stderr}"

    import sqlite3

    conn = sqlite3.connect(str(mig_db))
    try:
        rows = conn.execute(
            "SELECT slug, name_de, name_en, is_system, sort_order FROM wiki_categories ORDER BY sort_order ASC"
        ).fetchall()
    finally:
        conn.close()

    assert rows == [
        ("general", "Allgemein", "General", 1, 10),
        ("circuit_note", "Schaltungsnotiz", "Circuit Note", 1, 20),
        ("repair_log", "Reparaturprotokoll", "Repair Log", 1, 30),
        ("guide", "Anleitung", "Guide", 1, 40),
        ("reference", "Referenz", "Reference", 1, 50),
    ]


@pytest.mark.asyncio
async def test_wiki_category_seeding_idempotency_and_display_name(wiki_cat_env) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        first = await WikiIndexService.seed_system_categories(session)
        second = await WikiIndexService.seed_system_categories(session)
        assert len(first) == 5
        assert [c.slug for c in second] == [
            "general",
            "circuit_note",
            "repair_log",
            "guide",
            "reference",
        ]
        gen = second[0]
        assert gen.is_system is True
        assert gen.display_name("de") == "Allgemein"
        assert gen.display_name("de-DE") == "Allgemein"
        assert gen.display_name("en") == "General"


@pytest.mark.asyncio
async def test_wiki_categories_rbac_inline_editor_filter_pills_frontmatter_and_admin_catalogs(
    wiki_cat_env,
) -> None:
    transport = ASGITransport(app=wiki_cat_env)
    settings = get_settings()
    session_factory = get_session_factory()

    # 1. Guest checks: POST /wiki/categories -> 403, /wiki/new -> 403, /wiki shows dynamic filter pills without + button
    async with AsyncClient(transport=transport, base_url="http://testserver") as guest_client:
        guest_post = await guest_client.post(
            "/wiki/categories",
            json={"name_de": "Gastversuch", "name_en": "Guest Attempt"},
        )
        assert guest_post.status_code == 403

        guest_form_post = await guest_client.post(
            "/wiki/categories",
            data={"name_de": "Gastversuch", "name_en": "Guest Attempt"},
        )
        assert guest_form_post.status_code == 403

        guest_wiki = await guest_client.get("/wiki")
        assert guest_wiki.status_code == 200
        assert 'data-testid="wiki-category-filter-pills"' in guest_wiki.text
        assert 'aria-label="Nach Kategorie filtern"' in guest_wiki.text
        for label in ("Alle", "Allgemein", "Schaltungsnotiz", "Reparaturprotokoll", "Anleitung", "Referenz"):
            assert label in guest_wiki.text
        assert 'data-testid="wiki-add-category-btn"' not in guest_wiki.text

    # 2. Custom read-only user without wiki:write / wiki:manage_categories also receives 403
    async with AsyncClient(transport=transport, base_url="http://testserver") as ro_client:
        login_ro = await ro_client.post(
            "/auth/login",
            data={"username": "otto_auditor", "password": "AuditorPass123"},
            follow_redirects=False,
        )
        assert login_ro.status_code == 303
        ro_cat = await ro_client.post(
            "/wiki/categories",
            json={"name_de": "Audit", "name_en": "Audit"},
        )
        assert ro_cat.status_code == 403

    # 3. Member user (`wiki:write` + `wiki:manage_categories`):
    #    - `/wiki/new` defaults to `general` ("Allgemein") and labels field "Kategorie" (DE) / "Category" (EN)
    #    - Shows `+` button & inline modal (`data-testid="wiki-add-category-btn"`, `data-testid="wiki-category-modal"`)
    #    - `POST /wiki/categories` returns 201 (and 200 if repeated idempotently)
    async with AsyncClient(transport=transport, base_url="http://testserver") as member_client:
        login_m = await member_client.post(
            "/auth/login",
            data={"username": "mila_member", "password": "MemberPass123"},
            follow_redirects=False,
        )
        assert login_m.status_code == 303

        new_de = await member_client.get("/wiki/new")
        assert new_de.status_code == 200
        assert '<label for="wiki-type-select">Kategorie</label>' in new_de.text
        assert '<option value="general" selected>' in new_de.text
        assert 'data-testid="wiki-add-category-btn"' in new_de.text
        assert 'data-testid="wiki-category-modal"' in new_de.text

        # Switch language cookie to English and verify "Category" + "General" + "Filter by category"
        await member_client.get("/lang/en", follow_redirects=False)
        new_en = await member_client.get("/wiki/new")
        assert new_en.status_code == 200
        assert '<label for="wiki-type-select">Category</label>' in new_en.text
        assert "General" in new_en.text

        wiki_en = await member_client.get("/wiki")
        assert wiki_en.status_code == 200
        assert 'aria-label="Filter by category"' in wiki_en.text
        assert 'data-category-pill="general"' in wiki_en.text

        await member_client.get("/lang/de", follow_redirects=False)

        create_resp = await member_client.post(
            "/wiki/categories",
            json={"name_de": "Messprotokoll", "name_en": "Measurement Log"},
        )
        assert create_resp.status_code == 201
        payload = create_resp.json()
        assert payload["ok"] is True
        assert payload["created"] is True
        custom_slug = payload["category"]["slug"]
        assert custom_slug == "measurement_log"
        assert payload["category"]["name_de"] == "Messprotokoll"
        assert payload["category"]["name_en"] == "Measurement Log"
        assert payload["category"]["display_name"] == "Messprotokoll"
        assert payload["category"]["is_system"] is False

        # Idempotent re-post returns 200 with existing category
        dup_resp = await member_client.post(
            "/wiki/categories",
            json={"name_de": "Messprotokoll", "name_en": "Measurement Log"},
        )
        assert dup_resp.status_code == 200
        assert dup_resp.json()["created"] is False

        # Save a new note without specifying page_type -> defaults to `general`
        save_default = await member_client.post(
            "/wiki/save",
            data={"title": "Allgemeine Werkstattnotiz", "body": "Werkbank Checkliste."},
            follow_redirects=False,
        )
        assert save_default.status_code == 303
        async with session_factory() as session:
            pg_def = await session.get(WikiPage, "allgemeine-werkstattnotiz")
            assert pg_def is not None
            assert pg_def.page_type == "general"

        # Save a note using the newly created custom category
        save_custom = await member_client.post(
            "/wiki/save",
            data={
                "title": "Fluke 87V Kalibrierung",
                "page_type": custom_slug,
                "body": "Referenzspannung 5.000 V gemessen.",
            },
            follow_redirects=False,
        )
        assert save_custom.status_code == 303

        # Dynamic filter pills in /wiki now render "Messprotokoll" (DE) and "Measurement Log" (EN)
        wiki_with_custom_de = await member_client.get(f"/wiki?type={custom_slug}")
        assert wiki_with_custom_de.status_code == 200
        assert f'data-category-pill="{custom_slug}"' in wiki_with_custom_de.text
        assert "Messprotokoll" in wiki_with_custom_de.text
        assert 'data-wiki-item="fluke-87v-kalibrierung"' in wiki_with_custom_de.text
        assert 'data-wiki-item="allgemeine-werkstattnotiz"' not in wiki_with_custom_de.text

        await member_client.get("/lang/en", follow_redirects=False)
        wiki_with_custom_en = await member_client.get(f"/wiki?category={custom_slug}")
        assert wiki_with_custom_en.status_code == 200
        assert "Measurement Log" in wiki_with_custom_en.text
        await member_client.get("/lang/de", follow_redirects=False)

    # 4. YAML Frontmatter compatibility on disk (`./data/wiki/*.md`):
    #    - `category: measurement_log` -> mapped to `measurement_log`
    #    - `type: repair_log` -> mapped to `repair_log`
    #    - `type: obsolete_unknown_type` -> mapped automatically to `general`
    #    - `category: non_existent_slug` -> mapped automatically to `general`
    (settings.wiki_dir / "fm-category-valid.md").write_text(
        "---\ntitle: Frontmatter Category Key\ncategory: measurement_log\n---\nValid custom category via category key.\n",
        encoding="utf-8",
    )
    (settings.wiki_dir / "fm-type-legacy.md").write_text(
        "---\ntitle: Frontmatter Legacy Type Key\ntype: repair_log\n---\nLegacy type key still works.\n",
        encoding="utf-8",
    )
    (settings.wiki_dir / "fm-unknown-slug.md").write_text(
        "---\ntitle: Unknown Frontmatter Category\ncategory: totally_unknown_xyz\n---\nFalls back to general.\n",
        encoding="utf-8",
    )
    (settings.wiki_dir / "fm-unknown-type.md").write_text(
        "---\ntitle: Unknown Frontmatter Type\ntype: mystery_legacy_99\n---\nAlso falls back to general.\n",
        encoding="utf-8",
    )

    async with session_factory() as session:
        await WikiIndexService.sync_all(session, force=True)
        pg_cat_valid = await session.get(WikiPage, "fm-category-valid")
        pg_type_legacy = await session.get(WikiPage, "fm-type-legacy")
        pg_unk_cat = await session.get(WikiPage, "fm-unknown-slug")
        pg_unk_type = await session.get(WikiPage, "fm-unknown-type")
        assert pg_cat_valid is not None and pg_cat_valid.page_type == "measurement_log"
        assert pg_type_legacy is not None and pg_type_legacy.page_type == "repair_log"
        assert pg_unk_cat is not None and pg_unk_cat.page_type == "general"
        assert pg_unk_type is not None and pg_unk_type.page_type == "general"

    # 5. Maintainer / Admin management in `/admin?tab=catalogs`:
    #    - Rename DE/EN of custom category
    #    - Cannot delete system category (`general`)
    #    - Deleting custom category reassigns affected notes (`fluke-87v-kalibrierung`, `fm-category-valid`) to `general`
    async with AsyncClient(transport=transport, base_url="http://testserver") as admin_client:
        login_a = await admin_client.post(
            "/auth/login",
            data={"username": "ada_admin", "password": "AdminPass123"},
            follow_redirects=False,
        )
        assert login_a.status_code == 303

        catalogs_page = await admin_client.get("/admin?tab=catalogs")
        assert catalogs_page.status_code == 200
        assert 'data-testid="admin-wiki-categories-card"' in catalogs_page.text
        assert 'data-wiki-category-slug="general"' in catalogs_page.text
        assert 'data-wiki-category-slug="measurement_log"' in catalogs_page.text
        assert 'data-testid="delete-wiki-cat-general"' not in catalogs_page.text
        assert 'data-testid="delete-wiki-cat-measurement_log"' in catalogs_page.text

        # Rename custom category DE/EN via HTMX
        rename_resp = await admin_client.post(
            "/admin/wiki-categories/measurement_log/rename",
            data={"name_de": "Kalibrierbericht", "name_en": "Calibration Report"},
            headers={"HX-Request": "true"},
        )
        assert rename_resp.status_code == 200
        assert "Kalibrierbericht" in rename_resp.text
        assert "Calibration Report" in rename_resp.text

        # /wiki detail view & sidebar immediately show the renamed label
        detail_after_rename = await admin_client.get("/wiki/fluke-87v-kalibrierung")
        assert detail_after_rename.status_code == 200
        assert "Kalibrierbericht" in detail_after_rename.text

        # Attempting to delete system category `general` returns an error banner and preserves `general`
        sys_del_resp = await admin_client.post(
            "/admin/wiki-categories/general/delete",
            headers={"HX-Request": "true"},
        )
        assert sys_del_resp.status_code == 200
        assert "System wiki categories cannot be deleted." in sys_del_resp.text

        # Delete custom category `measurement_log` -> affected notes automatically fall back to `general`
        del_resp = await admin_client.post(
            "/admin/wiki-categories/measurement_log/delete",
            headers={"HX-Request": "true"},
        )
        assert del_resp.status_code == 200
        assert 'data-wiki-category-slug="measurement_log"' not in del_resp.text

        async with session_factory() as session:
            assert await session.get(WikiCategory, "measurement_log") is None
            assert await session.get(WikiCategory, "general") is not None
            pg1 = await session.get(WikiPage, "fluke-87v-kalibrierung")
            pg2 = await session.get(WikiPage, "fm-category-valid")
            assert pg1 is not None and pg1.page_type == "general"
            assert pg2 is not None and pg2.page_type == "general"

        disk_after = (settings.wiki_dir / "fluke-87v-kalibrierung.md").read_text(encoding="utf-8")
        assert "category: general" in disk_after
        assert "type: general" in disk_after
