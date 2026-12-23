from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Category, Role, User
from app.services import (
    AuthService,
    CategoryResolverService,
    InventoryService,
    get_i18n_service,
)


@pytest.fixture
async def lit_shelf_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'shelf.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as s:
        await AuthService.bootstrap_defaults(s)
        await CategoryResolverService.seed_all_plugins(s)
        get_i18n_service().reload()
        loc = await InventoryService.create_location(s, name="Shelf A")
        tech_cat = (await s.execute(select(Category).where(Category.slug == "literature.technical"))).scalar_one_or_none()
        sci_cat = (await s.execute(select(Category).where(Category.slug == "literature.science"))).scalar_one_or_none()
        roles = {r.name: r for r in (await s.execute(select(Role))).scalars().all()}
        bob = User(
            username="bob",
            display_name="Bob",
            password_hash=AuthService.hash_secret("pass"),
            is_active=True,
            role_id=roles["member"].id,
        )
        s.add(bob)
        await s.commit()
        await s.refresh(bob)

        book_cover = await InventoryService.create_item(
            s,
            name="The Art of Electronics",
            category_id=tech_cat.id if tech_cat else None,
            plugin_type="literature",
            unit="pcs",
            user_id=bob.id,
            attributes={
                "isbn": "9780521809269",
                "author": "Paul Horowitz",
                "cover_url": "/static/test-cover.jpg",
            },
            storage_location_id=loc.id,
            initial_quantity=1,
        )
        book_nocover = await InventoryService.create_item(
            s,
            name="Linear Algebra Done Right",
            category_id=sci_cat.id if sci_cat else None,
            plugin_type="literature",
            unit="pcs",
            user_id=bob.id,
            attributes={
                "author": "Sheldon Axler",
                "format": "PDF",
            },
            storage_location_id=loc.id,
            initial_quantity=1,
        )
        book_lent = await InventoryService.create_item(
            s,
            name="Clean Architecture",
            category_id=tech_cat.id if tech_cat else None,
            plugin_type="literature",
            unit="pcs",
            user_id=bob.id,
            attributes={
                "isbn": "9780134494166",
                "author": "Robert C. Martin",
            },
            storage_location_id=loc.id,
            initial_quantity=1,
        )
        book_lent.lent_to_user_id = bob.id
        s.add(book_lent)
        await s.commit()

        ids = {
            "cover": book_cover.id,
            "nocover": book_nocover.id,
            "lent": book_lent.id,
        }

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, ids
    await dispose_engine()
    get_settings.cache_clear()


async def test_literature_view_switcher_only_on_literature_domain(lit_shelf_env) -> None:
    client, _ = lit_shelf_env

    lit_resp = await client.get("/inventory?domain=literature")
    assert lit_resp.status_code == 200
    assert 'data-testid="literature-view-switch"' in lit_resp.text
    assert "beaker_literature_view" in lit_resp.text
    assert "beaker_literature_card_size" in lit_resp.text
    assert 'data-testid="literature-view-list-btn"' in lit_resp.text
    assert 'data-testid="literature-view-grid-btn"' in lit_resp.text
    assert 'data-testid="literature-view-shelf-btn"' in lit_resp.text
    assert 'data-testid="literature-size-switch"' in lit_resp.text
    assert 'data-testid="literature-size-s-btn"' in lit_resp.text
    assert 'data-testid="literature-size-m-btn"' in lit_resp.text
    assert 'data-testid="literature-size-l-btn"' in lit_resp.text

    elec_resp = await client.get("/inventory?domain=electronics")
    assert elec_resp.status_code == 200
    assert 'data-testid="literature-view-switch"' not in elec_resp.text
    assert 'data-testid="literature-size-switch"' not in elec_resp.text
    assert 'data-testid="literature-grid-view"' not in elec_resp.text
    assert 'data-testid="literature-shelf-view"' not in elec_resp.text


async def test_literature_grid_view_flat_cards_without_ledges(lit_shelf_env) -> None:
    client, ids = lit_shelf_env

    resp = await client.get("/inventory?domain=literature")
    assert resp.status_code == 200
    html = resp.text

    assert 'data-testid="literature-grid-view"' in html
    grid_part = html.split('data-testid="literature-grid-view"', 1)[1].split('data-testid="literature-shelf-view"', 1)[0]
    assert 'data-testid="literature-shelf-section"' not in grid_part
    assert 'lit-shelf-ledge' not in grid_part
    assert f'data-testid="literature-grid-card-{ids["cover"]}"' in grid_part
    assert f'data-testid="literature-grid-card-{ids["nocover"]}"' in grid_part
    assert f'data-testid="literature-grid-card-{ids["lent"]}"' in grid_part
    assert f'data-testid="literature-grid-borrowed-{ids["lent"]}"' in grid_part
    assert f'openItemDrawer({ids["cover"]})' in grid_part


async def test_literature_shelf_view_cards_covers_and_borrowed_badge(lit_shelf_env) -> None:
    client, ids = lit_shelf_env

    resp = await client.get("/inventory?domain=literature")
    assert resp.status_code == 200
    html = resp.text

    assert 'data-testid="literature-shelf-view"' in html
    assert 'data-testid="literature-shelf-section"' in html
    assert 'class="lit-shelf-ledge"' in html

    # Book with cover image
    assert f'data-testid="literature-shelf-card-{ids["cover"]}"' in html
    assert 'src="/static/test-cover.jpg"' in html
    assert f'openItemDrawer({ids["cover"]})' in html

    # Book without cover image renders typographic fallback cover + format badge
    assert f'data-testid="literature-shelf-card-{ids["nocover"]}"' in html
    assert "lit-book-typo-cover" in html
    assert "Sheldon Axler" in html
    assert "Linear Algebra Done Right" in html
    assert "PDF" in html

    # Borrowed book has top-right borrowed badge in shelf view
    assert f'data-testid="literature-shelf-borrowed-{ids["lent"]}"' in html
    assert f'data-testid="literature-shelf-borrowed-{ids["cover"]}"' not in html

    # Shelf view section itself must not render stock steppers or TOTAL STOCK
    shelf_part = html.split('data-testid="literature-shelf-view"', 1)[1].split("</section>", 1)[0]
    assert "btn-stepper" not in shelf_part
    assert "TOTAL STOCK" not in shelf_part
