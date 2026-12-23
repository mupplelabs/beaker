from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Item, ItemStock, StorageLocation, User
from app.services import AiJobService, AuthService, CategoryResolverService, WikiIndexService
from plugins.filament.color_groups import classify_color_group, delta_e_cie76, hex_to_lab


@pytest.mark.parametrize(
    ("color_hex", "color_name", "expected"),
    [
        ("#FFFFFF", None, "white"),
        ("#000000", None, "black"),
        ("#BC0900FF", None, "red"),
        ("BC0900FF", None, "red"),
        ("#B47A3C", None, "brown"),
        ("#1E3A8A", None, "blue"),
        (None, None, None),
        ("", "", None),
        (None, "Wood PLA", "brown"),
        (None, "Holz Natur", "brown"),
        ("#E6D2B5", "Beige Matte", "brown"),
        ("#808080", None, "gray"),
        ("#F97316", None, "orange"),
        ("#EAB308", None, "yellow"),
        ("#00AE42", None, "green"),
        ("#0086D6", None, "cyan"),
        ("#A855F7", None, "purple"),
        ("#EC4899", None, "pink"),
    ],
)
def test_classify_color_group(
    color_hex: str | None,
    color_name: str | None,
    expected: str | None,
) -> None:
    assert classify_color_group(color_hex, color_name) == expected


@pytest.fixture()
async def filament_color_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    data_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "beaker_filament_colors.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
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
        await session.commit()

        pla_cat = (
            await session.execute(select(Category).where(Category.slug == "filament.pla"))
        ).scalar_one()
        petg_cat = (
            await session.execute(select(Category).where(Category.slug == "filament.petg"))
        ).scalar_one()

        loc_rack = StorageLocation(name="Drybox A", code="DRY-A")
        loc_shelf = StorageLocation(name="Shelf B", code="SHF-B")
        session.add_all([loc_rack, loc_shelf])
        await session.flush()

        red_spool = Item(
            name="Bambu PLA Crimson",
            plugin_type="filament",
            category_id=pla_cat.id,
            attributes={
                "material": "PLA",
                "brand": "Bambu Lab",
                "color_name": "Crimson",
                "color_hex": "BC0900FF",
                "net_weight_g": 850.0,
            },
        )
        blue_spool = Item(
            name="Prusament PETG Cobalt",
            plugin_type="filament",
            category_id=petg_cat.id,
            attributes={
                "material": "PETG",
                "brand": "Prusament",
                "color_name": "Cobalt Blue",
                "color_hex": "#1E3A8A",
                "net_weight_g": 450.0,
            },
        )
        wood_spool = Item(
            name="eSUN PLA Wood",
            plugin_type="filament",
            category_id=pla_cat.id,
            min_quantity=1,
            attributes={
                "material": "PLA",
                "brand": "eSUN",
                "color_name": "Wood",
                "color_hex": "#B47A3C",
                "net_weight_g": 120.0,
                "fill_level": "LOW",
            },
        )
        session.add_all([red_spool, blue_spool, wood_spool])
        await session.flush()

        session.add_all(
            [
                ItemStock(
                    item_id=red_spool.id,
                    storage_location_id=loc_rack.id,
                    quantity=1,
                ),
                ItemStock(
                    item_id=blue_spool.id,
                    storage_location_id=loc_shelf.id,
                    quantity=1,
                ),
                ItemStock(
                    item_id=wood_spool.id,
                    storage_location_id=loc_rack.id,
                    quantity=1,
                ),
            ]
        )
        await session.commit()

        ids = {
            "pla_cat_id": pla_cat.id,
            "loc_rack_id": loc_rack.id,
            "loc_shelf_id": loc_shelf.id,
        }

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, ids

    await dispose_engine()


@pytest.mark.asyncio
async def test_filament_color_group_filter_and_chips(filament_color_env) -> None:
    client, ids = filament_color_env

    # 1. Library view renders color-group chips with counts
    r_all = await client.get("/inventory?domain=filament")
    assert r_all.status_code == 200
    assert 'data-testid="filament-color-chips"' in r_all.text
    assert 'data-testid="filament-color-chip-all"' not in r_all.text
    assert 'data-testid="filament-color-chip-red"' in r_all.text
    assert 'data-testid="filament-color-chip-blue"' in r_all.text
    assert 'data-testid="filament-color-chip-brown"' in r_all.text
    assert 'data-testid="filament-color-chip-green"' not in r_all.text
    assert "Bambu PLA Crimson" in r_all.text
    assert "Prusament PETG Cobalt" in r_all.text
    assert "eSUN PLA Wood" in r_all.text

    # 2. Filter by color_group=red (and verify active chip toggles back to "")
    r_red = await client.get("/inventory?domain=filament&color_group=red")
    assert r_red.status_code == 200
    assert "Bambu PLA Crimson" in r_red.text
    assert "Prusament PETG Cobalt" not in r_red.text
    assert "eSUN PLA Wood" not in r_red.text
    assert 'data-testid="filament-color-chip-red"' in r_red.text
    assert 'href="/inventory?domain=filament"' in r_red.text

    # 3. Combine color_group with location_id, category_id, q, low_only
    r_combo = await client.get(
        f"/inventory?domain=filament&color_group=brown&location_id={ids['loc_rack_id']}&category_id={ids['pla_cat_id']}&low_only=1&q=eSUN"
    )
    assert r_combo.status_code == 200
    assert "eSUN PLA Wood" in r_combo.text
    assert "Bambu PLA Crimson" not in r_combo.text
    assert "Prusament PETG Cobalt" not in r_combo.text

    # 4. Non-filament domains do not render filament color chips
    r_elec = await client.get("/inventory?domain=electronics")
    assert r_elec.status_code == 200
    assert 'data-testid="filament-color-chips"' not in r_elec.text


@pytest.mark.asyncio
async def test_filament_color_text_search(filament_color_env) -> None:
    client, _ = filament_color_env

    # Search by German color group name
    r_de = await client.get("/inventory?domain=filament&q=rot")
    assert r_de.status_code == 200
    assert "Bambu PLA Crimson" in r_de.text
    assert "Prusament PETG Cobalt" not in r_de.text

    # Search by English color group name
    r_en = await client.get("/inventory?domain=filament&q=blue")
    assert r_en.status_code == 200
    assert "Prusament PETG Cobalt" in r_en.text
    assert "Bambu PLA Crimson" not in r_en.text

    # Search by hex without '#'
    r_hex = await client.get("/inventory?domain=filament&q=BC0900")
    assert r_hex.status_code == 200
    assert "Bambu PLA Crimson" in r_hex.text
    assert "Prusament PETG Cobalt" not in r_hex.text

    # Search by hex with '#'
    r_hex_hash = await client.get("/inventory?domain=filament&q=%23BC0900")
    assert r_hex_hash.status_code == 200
    assert "Bambu PLA Crimson" in r_hex_hash.text


def test_delta_e_cie76_perceptual_distance() -> None:
    assert hex_to_lab("#BC0900") is not None
    assert hex_to_lab("invalid") is None
    assert delta_e_cie76("#BC0900", "bc0900ff") == pytest.approx(0.0, abs=1e-9)
    assert delta_e_cie76(None, "#BC0900") is None

    de_red_dark = delta_e_cie76("#FF0000", "#BC0900")
    de_red_blue = delta_e_cie76("#FF0000", "#1E3A8A")
    assert de_red_dark is not None and de_red_blue is not None
    assert de_red_dark < de_red_blue


@pytest.mark.asyncio
async def test_filament_match_hex_sorting_and_filtering(filament_color_env) -> None:
    client, ids = filament_color_env

    # 1. Sort by match_hex=BC0900 (without '#'): Crimson first, then Wood, then Cobalt Blue
    r_match = await client.get("/inventory?domain=filament&match_hex=BC0900")
    assert r_match.status_code == 200
    assert 'data-testid="filament-color-match-trigger"' in r_match.text
    assert 'data-testid="filament-camera-input"' in r_match.text
    assert 'capture="environment"' in r_match.text
    assert 'data-testid="active-filter-chip-match_hex"' in r_match.text
    assert "#BC0900" in r_match.text
    assert "100%" in r_match.text
    assert "Sehr nah" in r_match.text

    pos_crimson = r_match.text.index("Bambu PLA Crimson")
    pos_wood = r_match.text.index("eSUN PLA Wood")
    pos_cobalt = r_match.text.index("Prusament PETG Cobalt")
    assert pos_crimson < pos_wood < pos_cobalt

    # 2. 8-digit hex with '#' normalizes identically
    r_match8 = await client.get("/inventory?domain=filament&match_hex=%23bc0900ff")
    assert r_match8.status_code == 200
    assert 'data-testid="active-filter-chip-match_hex"' in r_match8.text
    assert r_match8.text.index("Bambu PLA Crimson") < r_match8.text.index("Prusament PETG Cobalt")

    # 3. Combinable with q, category_id, location_id, low_only
    r_combo = await client.get(
        f"/inventory?domain=filament&match_hex=BC0900&location_id={ids['loc_rack_id']}&category_id={ids['pla_cat_id']}&low_only=1&q=eSUN"
    )
    assert r_combo.status_code == 200
    assert "eSUN PLA Wood" in r_combo.text
    assert "Bambu PLA Crimson" not in r_combo.text
    assert "Prusament PETG Cobalt" not in r_combo.text
