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


@pytest.fixture()
async def inv_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    docs_dir = tmp_path / "docs"
    data_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    db_path = data_dir / "beaker_inv_filters.db"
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
async def test_domain_specific_search_labels_placeholders_and_queries(inv_env) -> None:
    client, session_factory = inv_env

    async with session_factory() as session:
        loc = StorageLocation(name="Bin R1-C3", code="R1-C3")
        session.add(loc)
        await session.flush()

        cats = {
            c.slug: c
            for c in (await session.execute(select(Category))).scalars().all()
        }

        el_item = Item(
            name="Precision Resistor 4.7k",
            plugin_type="electronics",
            category_id=cats["electronics"].id if "electronics" in cats else None,
            attributes={
                "mpn": "RC0805FR-074K7L",
                "value": "4.7k",
                "footprint": "SOIC-8",
                "manufacturer": "Yageo",
            },
        )
        fil_item = Item(
            name="Bambu PLA Matte",
            plugin_type="filament",
            category_id=cats["filament.pla"].id if "filament.pla" in cats else None,
            attributes={
                "material": "PLA",
                "color_name": "Jade White",
                "brand": "Bambu Lab",
                "rfid_uid": "A1B2C3D4E5",
                "ams_slot": 2,
            },
        )
        fast_item = Item(
            name="Socket Cap Screw",
            plugin_type="fasteners",
            category_id=cats["fasteners.screws_bolts"].id if "fasteners.screws_bolts" in cats else None,
            attributes={
                "standard": "DIN 912",
                "thread": "M4",
                "length": "16 mm",
                "head_type": "Socket Cap",
                "drive": "Hex",
                "material": "A2",
            },
        )
        lit_item = Item(
            name="The Art of Electronics",
            plugin_type="literature",
            category_id=cats["literature.technical"].id if "literature.technical" in cats else None,
            attributes={
                "author": "Paul Horowitz",
                "isbn": "978-0-521-80926-9",
                "publisher": "Cambridge University Press",
                "year": "2015",
                "tags": ["analog", "circuits"],
            },
        )
        session.add_all([el_item, fil_item, fast_item, lit_item])
        await session.flush()

        session.add(ItemStock(item_id=el_item.id, storage_location_id=loc.id, quantity=10))
        await session.commit()

    # 1. Electronics labels, placeholders & queries
    r_el = await client.get("/inventory?domain=electronics")
    assert r_el.status_code == 200
    assert "Search electronics" in r_el.text
    assert "footprint (DIP-8, SOIC-8)" in r_el.text
    assert "Precision Resistor 4.7k" in (await client.get("/inventory?domain=electronics&q=SOIC-8")).text
    assert "Precision Resistor 4.7k" in (await client.get("/inventory?domain=electronics&q=Yageo")).text
    assert "Precision Resistor 4.7k" in (await client.get(f"/inventory?domain=electronics&q=4.7k%20bkr:loc:{loc.id}")).text

    # 2. Filament labels, placeholders & queries
    r_fil = await client.get("/inventory?domain=filament")
    assert r_fil.status_code == 200
    assert "Search filament" in r_fil.text
    assert "Jade White" in r_fil.text
    assert "Bambu PLA Matte" in (await client.get("/inventory?domain=filament&q=Jade%20White")).text
    assert "Bambu PLA Matte" in (await client.get("/inventory?domain=filament&q=A1B2C3D4E5")).text
    assert "Bambu PLA Matte" in (await client.get("/inventory?domain=filament&q=AMS-2")).text

    # 3. Fasteners labels, placeholders & queries
    r_fast = await client.get("/inventory?domain=fasteners")
    assert r_fast.status_code == 200
    assert "Search fasteners" in r_fast.text
    assert "DIN 84" in r_fast.text
    assert "Socket Cap Screw" in (await client.get("/inventory?domain=fasteners&q=DIN%20912")).text
    assert "Socket Cap Screw" in (await client.get("/inventory?domain=fasteners&q=M4x16")).text
    assert "Socket Cap Screw" in (await client.get("/inventory?domain=fasteners&q=A2")).text

    # 4. Literature labels, placeholders & queries
    r_lit = await client.get("/inventory?domain=literature")
    assert r_lit.status_code == 200
    assert "Search literature" in r_lit.text
    assert "Search title, author, ISBN…" in r_lit.text
    assert "The Art of Electronics" in (await client.get("/inventory?domain=literature&q=Horowitz")).text
    assert "The Art of Electronics" in (await client.get("/inventory?domain=literature&q=9780521809269")).text
    assert "The Art of Electronics" in (await client.get("/inventory?domain=literature&q=circuits")).text


@pytest.mark.asyncio
async def test_quick_filter_pills_all_domains_and_isolation(inv_env) -> None:
    client, session_factory = inv_env

    async with session_factory() as session:
        user = (await session.execute(select(User))).scalars().first()
        cats = {
            c.slug: c
            for c in (await session.execute(select(Category))).scalars().all()
        }

        fil_pla = Item(
            name="Spool PLA",
            plugin_type="filament",
            category_id=cats["filament.pla"].id,
            attributes={"material": "PLA"},
        )
        fil_pacf = Item(
            name="Spool PA-CF",
            plugin_type="filament",
            category_id=cats["filament.engineering"].id,
            attributes={"material": "PA-CF"},
        )
        fast_m3 = Item(
            name="M3 Nut",
            plugin_type="fasteners",
            category_id=cats["fasteners.nuts"].id,
            attributes={"thread": "M3"},
        )
        fast_m25 = Item(
            name="M2.5 Screw",
            plugin_type="fasteners",
            category_id=cats["fasteners.screws_bolts"].id,
            attributes={"thread": "M2.5"},
        )
        lit_fiction = Item(
            name="Dune Novel",
            plugin_type="literature",
            category_id=cats["literature.fiction"].id,
            attributes={"author": "Frank Herbert"},
            lent_to_user_id=user.id if user else None,
        )
        lit_nonfic = Item(
            name="Maker Guide",
            plugin_type="literature",
            category_id=cats["literature.non_fiction"].id,
            attributes={"author": "Maker"},
            lent_to_user_id=None,
        )
        session.add_all([fil_pla, fil_pacf, fast_m3, fast_m25, lit_fiction, lit_nonfic])
        await session.commit()

    # Filament: dynamic PA-CF pill appears + PLA pill filters strictly
    r_fil = await client.get("/inventory?domain=filament")
    assert "All Filaments" in r_fil.text
    assert "PA-CF" in r_fil.text
    r_fil_pla = await client.get("/inventory?domain=filament&class=pla")
    assert "Spool PLA" in r_fil_pla.text
    assert "Spool PA-CF" not in r_fil_pla.text

    # Fasteners: pills + M2 does NOT match M2.5, Nuts matches M3 Nut only
    r_fast = await client.get("/inventory?domain=fasteners")
    assert "All Fasteners" in r_fast.text
    assert "Screws &amp; Bolts" in r_fast.text or "Screws & Bolts" in r_fast.text
    r_fast_nuts = await client.get("/inventory?domain=fasteners&class=nuts")
    assert "M3 Nut" in r_fast_nuts.text
    assert "M2.5 Screw" not in r_fast_nuts.text
    r_fast_m2 = await client.get("/inventory?domain=fasteners&class=m2")
    assert "M2.5 Screw" not in r_fast_m2.text

    # Literature: Fiction does NOT match Non-Fiction; On the shelf / Lent out work
    r_lit = await client.get("/inventory?domain=literature")
    assert "All Literature" in r_lit.text
    assert "On the shelf" in r_lit.text
    assert "Lent out" in r_lit.text
    r_lit_fic = await client.get("/inventory?domain=literature&class=fiction")
    assert "Dune Novel" in r_lit_fic.text
    assert "Maker Guide" not in r_lit_fic.text
    r_lit_shelf = await client.get("/inventory?domain=literature&class=on_shelf")
    assert "Maker Guide" in r_lit_shelf.text
    assert "Dune Novel" not in r_lit_shelf.text
    r_lit_lent = await client.get("/inventory?domain=literature&class=lent_out")
    assert "Dune Novel" in r_lit_lent.text
    assert "Maker Guide" not in r_lit_lent.text


@pytest.mark.asyncio
async def test_filament_subtabs_hide_filter_bar_and_combobox_isolation(inv_env) -> None:
    client, _ = inv_env

    # Filament tab=ams and tab=queue hide quick pills & search panel initially
    r_ams = await client.get("/inventory?domain=filament&tab=ams")
    assert r_ams.status_code == 200
    assert 'x-show="filamentTab === \'library\'"' in r_ams.text
    assert "display: none;" in r_ams.text

    # Searchable comboboxes replace native <select> and isolate categories per domain
    r_lit = await client.get("/inventory?domain=literature")
    assert 'data-testid="inv-filter-location-combobox"' in r_lit.text
    assert 'data-testid="inv-filter-category-combobox"' in r_lit.text
    assert '<select id="inv-filter-location"' not in r_lit.text
    assert '<select id="inv-filter-category"' not in r_lit.text
    assert "Search location..." in r_lit.text
    assert "Search category..." in r_lit.text
    cat_section = r_lit.text.split('data-testid="inv-filter-category-combobox"', 1)[1].split("</div>", 1)[0]
    assert "Literature" in cat_section
    assert "Music" in cat_section
    assert "Resistors" not in cat_section
