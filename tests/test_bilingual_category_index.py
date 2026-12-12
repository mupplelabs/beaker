from __future__ import annotations

from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import create_engine, select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item
from app.services import (
    AiJobService,
    AuthService,
    CategoryResolverService,
    InventoryService,
)


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_bilingual_cat.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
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


def test_category_display_name_locale_fallbacks() -> None:
    bilingual = Category(
        slug="electronics.passives.resistors",
        plugin_type="electronics",
        name_en="Resistors",
        name_de="Widerstände",
        is_system=True,
    )
    assert bilingual.display_name("en") == "Resistors"
    assert bilingual.display_name("de") == "Widerstände"
    assert bilingual.display_name("de-DE") == "Widerstände"
    assert bilingual.has_missing_translation is False

    en_only = Category(
        slug="electronics.custom_en",
        plugin_type="electronics",
        name_en="RF Attenuators",
        name_de=None,
    )
    assert en_only.display_name("en") == "RF Attenuators"
    assert en_only.display_name("de") == "RF Attenuators"
    assert en_only.has_missing_translation is True

    de_only = Category(
        slug="electronics.custom_de",
        plugin_type="electronics",
        name_en="",
        name_de="Spezialklemmen",
    )
    assert de_only.display_name("de") == "Spezialklemmen"
    assert de_only.display_name("en") == "Spezialklemmen"
    assert de_only.has_missing_translation is True


def test_idempotent_migration_deduplicates_mixed_en_de_categories_preserving_items(
    tmp_path: Path,
) -> None:
    legacy_db = tmp_path / "legacy_beaker.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute(
        "CREATE TABLE categories ("
        "id INTEGER PRIMARY KEY, "
        "parent_id INTEGER REFERENCES categories(id), "
        "name VARCHAR(120) NOT NULL, "
        "plugin_type VARCHAR(64)"
        ")"
    )
    conn.execute("CREATE INDEX ix_categories_name ON categories(name)")
    conn.execute(
        "CREATE TABLE items ("
        "id INTEGER PRIMARY KEY, "
        "name VARCHAR(200) NOT NULL, "
        "category_id INTEGER REFERENCES categories(id)"
        ")"
    )

    # Mirror mixed DE/EN categories from legacy beaker.db
    conn.executemany(
        "INSERT INTO categories (id, parent_id, name, plugin_type) VALUES (?, ?, ?, ?)",
        [
            (10, None, "Elektronik", "electronics"),
            (15, None, "Electronics", "electronics"),
            (2, 10, "Resistors", "electronics"),
            (17, 15, "Widerstände", "electronics"),
            (4, 10, "Semiconductors", "electronics"),
            (5, 4, "Transistors", "electronics"),
            (14, 10, "Transistoren", "electronics"),
            (7, 10, "Integrated Circuits", "electronics"),
            (11, 10, "Integrierte Schaltkreise (ICs)", "electronics"),
            (12, 11, "Analog-ICs", "electronics"),
            (90, 15, "Spezialgehäuse", "electronics"),
        ],
    )
    conn.executemany(
        "INSERT INTO items (id, name, category_id) VALUES (?, ?, ?)",
        [
            (101, "10k Resistor", 2),
            (102, "470k Widerstand", 17),
            (103, "2N2222A", 14),
            (104, "BC547B", 5),
            (105, "CD4011BE", 7),
            (106, "DIP-14 IC", 11),
            (107, "TL072CP", 12),
            (108, "Alu-Gehäuse", 90),
        ],
    )
    conn.commit()
    conn.close()

    sync_engine = create_engine(f"sqlite:///{legacy_db}")
    with sync_engine.begin() as sconn:
        stats_first = CategoryResolverService.migrate_and_deduplicate_categories_sync(sconn)
    assert stats_first["merged_duplicates"] >= 4
    assert stats_first["reassigned_items"] >= 3

    # Second run must be strictly idempotent (0 additional merges/reassignments)
    with sync_engine.begin() as sconn:
        stats_second = CategoryResolverService.migrate_and_deduplicate_categories_sync(sconn)
    assert stats_second["merged_duplicates"] == 0
    assert stats_second["reassigned_items"] == 0
    sync_engine.dispose()

    verify = sqlite3.connect(str(legacy_db))
    cols = {r[1] for r in verify.execute("PRAGMA table_info(categories)").fetchall()}
    assert {"id", "parent_id", "slug", "plugin_type", "name_en", "name_de", "aliases", "is_system"} <= cols
    assert "name" not in cols

    cats = {
        row[0]: {"id": row[1], "name_en": row[2], "name_de": row[3], "parent_id": row[4]}
        for row in verify.execute(
            "SELECT slug, id, name_en, name_de, parent_id FROM categories"
        ).fetchall()
    }
    assert "electronics" in cats
    assert cats["electronics"]["name_en"] == "Electronics"
    assert cats["electronics"]["name_de"] == "Elektronik"

    res_cat = cats["electronics.passives.resistors"]
    assert res_cat["name_en"] == "Resistors"
    assert res_cat["name_de"] == "Widerstände"

    item_cats = dict(verify.execute("SELECT id, category_id FROM items").fetchall())
    assert len(item_cats) == 8
    assert all(cid is not None for cid in item_cats.values())
    # Both legacy resistor items (from id=2 and id=17) now reference the single merged resistors category
    assert item_cats[101] == res_cat["id"]
    assert item_cats[102] == res_cat["id"]
    # Both transistor items (from id=5 and id=14) now reference the single merged transistors category
    assert item_cats[103] == cats["electronics.semiconductors.transistors"]["id"]
    assert item_cats[104] == cats["electronics.semiconductors.transistors"]["id"]
    # Both IC items (from id=7 and id=11) now reference electronics.ics, and Analog-ICs remained linked
    assert item_cats[105] == cats["electronics.ics"]["id"]
    assert item_cats[106] == cats["electronics.ics"]["id"]
    assert item_cats[107] == cats["electronics.ics.analog"]["id"]
    # Custom German-only category kept its item and recorded name_de with empty name_en
    custom_cat = cats["electronics.spezialgehaeuse"]
    assert custom_cat["name_de"] == "Spezialgehäuse"
    assert custom_cat["name_en"] == ""
    assert item_cats[108] == custom_cat["id"]
    verify.close()


async def test_category_resolver_matches_bilingual_aliases_and_persists_new_bilingual_category(
    client: AsyncClient,
) -> None:
    session_factory = get_session_factory()
    async with session_factory() as session:
        # Idempotent startup seeding check
        count_before = len(await InventoryService.list_categories(session))
        await CategoryResolverService.seed_all_plugins(session)
        cats = await InventoryService.list_categories(session)
        assert len(cats) == count_before
        assert any(c.slug == "electronics.passives.resistors" and c.is_system for c in cats)

        # 1. Exact slug resolution
        by_slug = CategoryResolverService.resolve_llm_category(
            cats,
            category_slug="electronics.passives.resistors",
            category_path=["Elektronik", "Widerstände"],
            target_language="de",
        )
        assert by_slug.is_new_category is False
        assert by_slug.category_path == ["Elektronik", "Passive Bauteile", "Widerstände"]

        # 2. German singular / compound alias resolution without slug -> must NOT flag is_new_category
        by_de_singular = CategoryResolverService.resolve_llm_category(
            cats,
            category_slug=None,
            category_path=["Elektronik", "Widerstand"],
            target_language="en",
        )
        assert by_de_singular.is_new_category is False
        assert by_de_singular.category_slug == "electronics.passives.resistors"
        assert by_de_singular.category_path == ["Electronics", "Passives", "Resistors"]

        by_alias = CategoryResolverService.resolve_llm_category(
            cats,
            category_slug=None,
            category_path=["Electronics", "SMD-Widerstände"],
            target_language="de",
        )
        assert by_alias.is_new_category is False
        assert by_alias.category_slug == "electronics.passives.resistors"

        # 3. Genuinely new leaf -> sets is_new_category=True and keeps bilingual labels
        new_res = CategoryResolverService.resolve_llm_category(
            cats,
            category_slug="electronics.sensors.tof_lidar",
            category_path=["Elektronik", "Sensoren", "ToF- & LiDAR-Sensoren"],
            suggested_category_en="ToF & LiDAR Sensors",
            suggested_category_de="ToF- & LiDAR-Sensoren",
            target_language="de",
        )
        assert new_res.is_new_category is True
        assert new_res.suggested_category_en == "ToF & LiDAR Sensors"
        assert new_res.suggested_category_de == "ToF- & LiDAR-Sensoren"

    # 4. Confirming a new AI category in Review stores both suggested_category_en and suggested_category_de on Category
    mock_llm = {
        "components": [
            {
                "ocr_text": "VL53L0X",
                "component_class": "board",
                "suggested_name": "VL53L0X Time-of-Flight Breakout",
                "description": "Laser-Distanzsensor bis 2m",
                "category_slug": "electronics.sensors.tof_lidar",
                "category_path": ["Elektronik", "Sensoren", "ToF- & LiDAR-Sensoren"],
                "suggested_category_en": "ToF & LiDAR Sensors",
                "suggested_category_de": "ToF- & LiDAR-Sensoren",
                "mpn": "VL53L0X",
                "package": "Module",
                "ymin": 0.1,
                "xmin": 0.1,
                "ymax": 0.8,
                "xmax": 0.8,
                "confidence": 0.95,
            }
        ]
    }
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        new=AsyncMock(return_value=mock_llm),
    ):
        cap_resp = await client.post(
            "/api/ai/capture-text",
            json={"prompt_text": "VL53L0X ToF Sensor", "target_language": "de"},
        )
    assert cap_resp.status_code == 200
    cap_item = cap_resp.json()["result"]
    assert cap_item["is_new_category"] is True
    assert cap_item["suggested_category_en"] == "ToF & LiDAR Sensors"
    assert cap_item["suggested_category_de"] == "ToF- & LiDAR-Sensoren"

    save_resp = await client.post(
        "/items/create",
        data={
            "name": cap_item["suggested_name"],
            "description": cap_item["description"],
            "category_slug": cap_item["category_slug"],
            "category_path_str": " > ".join(cap_item["category_path"]),
            "suggested_category_en": cap_item["suggested_category_en"],
            "suggested_category_de": cap_item["suggested_category_de"],
            "approve_new_category": "true",
            "initial_quantity": "4",
            "unit": "pcs",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303
    created_item_id = int(save_resp.headers["location"].rsplit("/", 1)[-1])

    async with session_factory() as session:
        saved_item = await session.get(Item, created_item_id)
        assert saved_item is not None and saved_item.category_id is not None
        saved_cat = await session.get(Category, saved_item.category_id)
        assert saved_cat is not None
        assert saved_cat.slug == "electronics.sensors.tof_lidar"
        assert saved_cat.name_en == "ToF & LiDAR Sensors"
        assert saved_cat.name_de == "ToF- & LiDAR-Sensoren"
        assert saved_cat.is_system is False
        assert saved_cat.has_missing_translation is False


async def test_ui_locale_switching_and_admin_bilingual_maintenance(client: AsyncClient) -> None:
    # Create an item in seeded Resistors category
    created = (
        await client.post(
            "/api/items",
            json={
                "name": "10k 0805 SMD",
                "category_path": ["Electronics", "Resistors"],
                "initial_quantity": 25,
            },
        )
    ).json()
    item_id = created["id"]

    # 1. English UI renders English category names across Inventory, Detail, and Drawer
    client.cookies.set("beaker_locale", "en")
    inv_en = await client.get("/inventory")
    assert inv_en.status_code == 200
    assert "Electronics › Passives › Resistors" in inv_en.text

    detail_en = await client.get(f"/items/{item_id}")
    assert detail_en.status_code == 200
    assert ">Resistors</a>" in detail_en.text

    drawer_en = await client.get(f"/items/{item_id}/drawer", headers={"HX-Request": "true"})
    assert drawer_en.status_code == 200
    assert ">Resistors</a>" in drawer_en.text

    # 2. Switching to German renders German category names consistently everywhere
    client.cookies.set("beaker_locale", "de")
    inv_de = await client.get("/inventory")
    assert inv_de.status_code == 200
    assert "Elektronik › Passive Bauteile › Widerstände" in inv_de.text

    detail_de = await client.get(f"/items/{item_id}")
    assert detail_de.status_code == 200
    assert ">Widerstände</a>" in detail_de.text

    drawer_de = await client.get(f"/items/{item_id}/drawer", headers={"HX-Request": "true"})
    assert drawer_de.status_code == 200
    assert ">Widerstände</a>" in drawer_de.text

    # 3. Admin Categories tab: create a one-sided category -> shows "Fehlende Übersetzung" badge
    hx_headers = {"HX-Request": "true"}
    add_one_sided = await client.post(
        "/admin/categories/create",
        headers=hx_headers,
        data={"category_path_str": "Electronics > RF Shielding"},
    )
    assert add_one_sided.status_code == 200
    assert 'data-testid="missing-translation-badge"' in add_one_sided.text
    assert "Fehlende Übersetzung" in add_one_sided.text

    cats_api = (await client.get("/api/admin/categories")).json()
    rf_cat = next(c for c in cats_api if c["name_en"] == "RF Shielding")
    assert rf_cat["missing_translation"] is True

    # 4. Auto-Translate Missing (LLM) batch-fills missing German label and clears warning badge
    fake_translation_payload = {
        "translations": [
            {
                "id": rf_cat["id"],
                "name_en": "RF Shielding",
                "name_de": "HF-Abschirmung",
            }
        ]
    }
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        new=AsyncMock(return_value=fake_translation_payload),
    ):
        auto_tr = await client.post(
            "/admin/categories/auto-translate",
            headers=hx_headers,
        )
    assert auto_tr.status_code == 200
    assert "HF-Abschirmung" in auto_tr.text
    assert 'data-testid="missing-translation-badge"' not in auto_tr.text

    # 5. Inline bilingual EN + DE edit & duplicate Merge
    inline_edit = await client.post(
        f"/admin/categories/{rf_cat['id']}/rename",
        headers=hx_headers,
        data={
            "name_en": "EMC & RF Shielding",
            "name_de": "EMV- & HF-Abschirmung",
        },
    )
    assert inline_edit.status_code == 200
    assert "EMC &amp; RF Shielding" in inline_edit.text or "EMC & RF Shielding" in inline_edit.text
    assert "EMV- &amp; HF-Abschirmung" in inline_edit.text or "EMV- & HF-Abschirmung" in inline_edit.text

    dup_item = (
        await client.post(
            "/api/items",
            json={
                "name": "Ferrite Sheet",
                "category_path": ["Electronics", "HF-Abschirmbleche"],
                "initial_quantity": 2,
            },
        )
    ).json()
    dup_cat_id = dup_item["category_id"]
    assert dup_cat_id != rf_cat["id"]

    merge_resp = await client.post(
        "/admin/categories/merge",
        headers=hx_headers,
        data={
            "source_category_id": str(dup_cat_id),
            "target_category_id": str(rf_cat["id"]),
        },
    )
    assert merge_resp.status_code == 200
    updated_cats = (await client.get("/api/admin/categories")).json()
    merged_target = next(c for c in updated_cats if c["id"] == rf_cat["id"])
    assert merged_target["item_count"] == 1
    assert "HF-Abschirmbleche" in merged_target["aliases"]
