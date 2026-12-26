from __future__ import annotations

from pathlib import Path
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    InventoryService,
    WikiIndexService,
)


@pytest.fixture()
async def domain_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    data_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "beaker_domain_isolation.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    WikiIndexService.clear_stat_cache()
    await AiJobService.clear_all_jobs()

    await configure_engine(db_url)
    await init_db()

    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        await session.commit()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, session_factory

    await dispose_engine()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_reject_cross_domain_category_assignment(domain_env) -> None:
    client, session_factory = domain_env

    async with session_factory() as session:
        elec_cat = (
            await session.execute(select(Category).where(Category.slug == "electronics.ics.analog"))
        ).scalar_one()
        lit_cat = (
            await session.execute(select(Category).where(Category.slug == "literature.technical"))
        ).scalar_one()
        elec_cat_id = elec_cat.id
        lit_cat_id = lit_cat.id

    # POST /api/items with literature + electronics.ics.analog category_id -> 400
    resp_post_id = await client.post(
        "/api/items",
        json={
            "name": "Cross Domain Book",
            "plugin_type": "literature",
            "category_id": elec_cat_id,
        },
    )
    assert resp_post_id.status_code == 400
    assert "electronics" in resp_post_id.json()["detail"].lower()

    # POST /api/items with literature + electronics.ics.analog category_slug -> 400
    resp_post_slug = await client.post(
        "/api/items",
        json={
            "name": "Cross Domain Book Slug",
            "plugin_type": "literature",
            "category_slug": "electronics.ics.analog",
        },
    )
    assert resp_post_slug.status_code == 400

    # Create valid literature item
    resp_create = await client.post(
        "/api/items",
        json={
            "name": "Arduino for Musicians",
            "plugin_type": "literature",
            "category_id": lit_cat_id,
            "attributes": {"isbn": "9780199309320", "author": "Brent Edstrom"},
        },
    )
    assert resp_create.status_code == 201
    item_id = resp_create.json()["id"]

    # PUT /api/items/{id} with electronics category -> 400
    resp_put = await client.put(
        f"/api/items/{item_id}",
        json={
            "name": "Arduino for Musicians",
            "category_id": elec_cat_id,
        },
    )
    assert resp_put.status_code == 400

    # PATCH /api/items/{id} with electronics category -> 400
    resp_patch = await client.patch(
        f"/api/items/{item_id}",
        json={
            "name": "Arduino for Musicians",
            "category_id": elec_cat_id,
        },
    )
    assert resp_patch.status_code == 400

    # Form POST /items/{id}/update with electronics category -> 400
    resp_form = await client.post(
        f"/items/{item_id}/update",
        data={
            "name": "Arduino for Musicians",
            "category_id": str(elec_cat_id),
        },
    )
    assert resp_form.status_code == 400


@pytest.mark.asyncio
async def test_category_filters_strictly_isolated_per_domain(domain_env) -> None:
    client, session_factory = domain_env

    async with session_factory() as session:
        for dom in ("electronics", "literature", "filament", "fasteners"):
            cats = await InventoryService.list_categories(session, plugin_type=dom)
            assert cats, f"Expected seeded categories for {dom}"
            assert all((c.plugin_type or "").lower() == dom for c in cats)

            paths = await InventoryService.build_category_paths(session, plugin_type=dom)
            cat_ids = {c.id for c in cats}
            assert set(paths.keys()) == cat_ids

        # Unknown domain must NOT fall back to electronics categories
        res = CategoryResolverService.resolve_llm_category(
            await InventoryService.list_categories(session),
            category_path=["Analog ICs"],
            plugin_type="nonexistent_domain",
        )
        assert res.matched_category is None
        assert res.is_new_category is True

    # /inventory?domain=literature must not render electronics/filament/fasteners categories in filter
    resp_lit = await client.get("/inventory?domain=literature")
    assert resp_lit.status_code == 200
    html_lit = resp_lit.text
    assert "Technical &amp; Engineering" in html_lit or "Technical & Engineering" in html_lit
    assert "Analog ICs" not in html_lit
    assert "Machine Screws" not in html_lit
    assert "PLA" not in html_lit

    # /inventory?domain=filament must only render filament categories
    resp_fil = await client.get("/inventory?domain=filament")
    assert resp_fil.status_code == 200
    html_fil = resp_fil.text
    assert "PLA" in html_fil
    assert "Analog ICs" not in html_fil
    assert "Technical Books" not in html_fil


@pytest.mark.asyncio
async def test_exclusive_edit_forms_and_attribute_preservation(domain_env) -> None:
    client, session_factory = domain_env

    async with session_factory() as session:
        lit_cat = (
            await session.execute(select(Category).where(Category.slug == "literature.technical"))
        ).scalar_one()
        elec_cat = (
            await session.execute(select(Category).where(Category.slug == "electronics.ics.analog"))
        ).scalar_one()
        fil_cat = (
            await session.execute(select(Category).where(Category.slug == "filament.pla"))
        ).scalar_one()
        fast_cat = (
            await session.execute(select(Category).where(Category.slug == "fasteners.screws_bolts.machine"))
        ).scalar_one()

        lit_item = await InventoryService.create_item(
            session,
            name="The Art of Electronics",
            user_id=1,
            plugin_type="literature",
            category_id=lit_cat.id,
            attributes={
                "isbn": "9780521809269",
                "author": "Paul Horowitz",
                "toc_url": "https://d-nb.info/example",
                "custom_shelf_note": "Top Shelf",
            },
        )
        elec_item = await InventoryService.create_item(
            session,
            name="NE555P",
            user_id=1,
            plugin_type="electronics",
            category_id=elec_cat.id,
            attributes={"mpn": "NE555P", "package": "DIP-8", "value": "555 Timer"},
        )
        fil_item = await InventoryService.create_item(
            session,
            name="Prusament PLA Black",
            user_id=1,
            plugin_type="filament",
            category_id=fil_cat.id,
            attributes={"material": "PLA", "brand": "Prusa", "color_hex": "#111111"},
        )
        fast_item = await InventoryService.create_item(
            session,
            name="M4x20 DIN 912",
            user_id=1,
            plugin_type="fasteners",
            category_id=fast_cat.id,
            attributes={"standard": "DIN 912", "thread": "M4", "length": "20 mm"},
        )

    # Literature edit screen: NO electronics fields, NO free-text Category Path, ONLY literature categories
    resp_lit = await client.get(f"/items/{lit_item.id}?edit=1")
    assert resp_lit.status_code == 200
    lit_html = resp_lit.text
    assert "Edit Book / Document" in lit_html
    assert 'name="category_id"' in lit_html
    assert 'name="category_path_str"' not in lit_html
    assert 'name="attr_isbn"' in lit_html
    assert 'name="attr_author"' in lit_html
    assert 'name="attr_edition"' in lit_html
    assert 'name="lent_to_user_id"' in lit_html
    assert 'name="attr_value"' not in lit_html
    assert 'name="attr_footprint"' not in lit_html
    assert 'name="attr_mpn"' not in lit_html
    assert 'name="attr_voltage"' not in lit_html
    assert "Analog ICs" not in lit_html

    # Save literature edit form and verify unknown attributes (toc_url, custom_shelf_note) are preserved
    resp_save = await client.post(
        f"/items/{lit_item.id}/update",
        data={
            "name": "The Art of Electronics (3rd Ed.)",
            "description": "Classic electronics textbook",
            "category_id": str(lit_cat.id),
            "attr_isbn": "9780521809269",
            "attr_author": "Paul Horowitz, Winfield Hill",
            "attr_edition": "3rd",
            "attr_pages": "1220",
        },
        follow_redirects=False,
    )
    assert resp_save.status_code == 303
    async with session_factory() as session:
        refreshed = await session.get(Item, lit_item.id)
        assert refreshed is not None
        assert refreshed.attributes.get("edition") == "3rd"
        assert refreshed.attributes.get("pages") == 1220
        assert refreshed.attributes.get("toc_url") == "https://d-nb.info/example"
        assert refreshed.attributes.get("custom_shelf_note") == "Top Shelf"
        assert "value" not in refreshed.attributes
        assert "footprint" not in refreshed.attributes

    # Electronics, Filament, Fasteners edit screens render their own domain-exclusive forms
    resp_elec = await client.get(f"/items/{elec_item.id}?edit=1")
    assert resp_elec.status_code == 200
    assert "Edit Component" in resp_elec.text
    assert 'name="attr_mpn"' in resp_elec.text
    assert 'name="attr_isbn"' not in resp_elec.text

    resp_fil = await client.get(f"/items/{fil_item.id}?edit=1")
    assert resp_fil.status_code == 200
    assert "Edit Filament Spool" in resp_fil.text
    assert 'name="attr_color_hex"' in resp_fil.text
    assert 'name="attr_mpn"' not in resp_fil.text

    resp_fast = await client.get(f"/items/{fast_item.id}?edit=1")
    assert resp_fast.status_code == 200
    assert "Edit Fastener" in resp_fast.text
    assert 'name="attr_thread"' in resp_fast.text
    assert 'name="attr_mpn"' not in resp_fast.text


def test_beaker_db_has_no_category_domain_mismatches() -> None:
    db_path = Path(__file__).resolve().parents[1] / "data" / "beaker.db"
    if not db_path.exists():
        pytest.skip("data/beaker.db not present")

    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        mismatches = cur.execute(
            """
            SELECT i.id, i.name, i.plugin_type, c.slug, c.plugin_type
            FROM items i
            JOIN categories c ON i.category_id = c.id
            WHERE LOWER(COALESCE(i.plugin_type, 'electronics')) != LOWER(COALESCE(c.plugin_type, ''))
            """
        ).fetchall()
        assert mismatches == []

        orphans = cur.execute(
            "SELECT id, slug FROM categories WHERE slug LIKE 'electronics_2%'"
        ).fetchall()
        assert orphans == []

        item_67 = cur.execute(
            """
            SELECT i.plugin_type, c.slug, c.plugin_type
            FROM items i
            LEFT JOIN categories c ON i.category_id = c.id
            WHERE i.id = 67
            """
        ).fetchone()
        if item_67 is not None:
            assert item_67[0] == "literature"
            assert item_67[1] is not None and item_67[1].startswith("literature")
            assert item_67[2] == "literature"
    finally:
        conn.close()
