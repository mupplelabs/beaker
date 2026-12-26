"""Tests for Paket 8B: fasteners & literature migration to Core Capabilities."""

from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, InventoryService
from app.services.lookup_service import get_lookup_registry
from app.services.plugin_service import get_plugin_loader_service


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    await AiJobService.clear_all_jobs()
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_paket8b.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    await dispose_engine()
    get_settings.cache_clear()


def test_fasteners_and_literature_manifests_declare_core_capabilities() -> None:
    loader = get_plugin_loader_service()
    fasteners = loader.get_plugin("fasteners")
    assert fasteners is not None
    assert fasteners.tracking.mode == "fill_level"
    assert fasteners.views.card.badges == ("standard", "thread", "length")

    literature = loader.get_plugin("literature")
    assert literature is not None
    assert literature.capabilities.lending is True
    assert literature.capture.modes == ("barcode", "manual")
    assert literature.capture.barcode_target == "isbn"
    assert literature.lookup.provider == "isbn"
    assert literature.views.enabled == ("list", "grid", "shelf")
    assert literature.views.card.cover_aspect == "portrait"

    summary_attr = next((a for a in literature.attributes if a.key == "summary"), None)
    assert summary_attr is not None
    assert summary_attr.attr_type == "multiline"

    setting_keys = {s.key for s in literature.settings}
    assert {
        "preferred_provider",
        "merge_fallback",
        "web_fallback",
        "web_fallback_order",
        "google_books_api_key",
    } <= setting_keys


def test_builtin_literature_lookup_py_loads_without_custom_script_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ALLOW_PLUGIN_LOOKUP_SCRIPTS", raising=False)
    get_settings.cache_clear()
    loader = get_plugin_loader_service()
    loader.reload_plugins()

    reg = get_lookup_registry()
    prov = reg.get("isbn")
    assert prov is not None
    assert prov.__class__.__module__ == "beaker_plugin_lookup_literature"


async def test_fasteners_and_literature_use_generic_edit_form_and_multiline_summary(
    client: AsyncClient,
) -> None:
    loc = (await client.post("/api/locations", json={"name": "Shelf S1"})).json()

    # Fasteners edit form uses generic template with fill_level select
    fast = (
        await client.post(
            "/api/items",
            json={
                "name": "M3x10 ISO 7380",
                "plugin_type": "fasteners",
                "category_path": ["Fasteners", "Screws"],
                "unit": "pcs",
                "initial_quantity": 50,
                "storage_location_id": loc["id"],
                "attributes": {"thread": "M3", "length": "10 mm", "standard": "ISO 7380"},
            },
        )
    ).json()
    fast_edit = await client.get(f"/items/{fast['id']}?edit=1")
    assert fast_edit.status_code == 200
    assert f'id="detail-edit-fill-{fast["id"]}"' in fast_edit.text
    assert 'name="fill_level"' in fast_edit.text

    # Literature edit form uses generic template with multiline summary textarea
    book = (
        await client.post(
            "/api/items",
            json={
                "name": "The Art of Electronics",
                "plugin_type": "literature",
                "category_path": ["Literature", "Technical"],
                "unit": "pcs",
                "initial_quantity": 1,
                "storage_location_id": loc["id"],
                "attributes": {
                    "isbn": "9780521809269",
                    "author": "Paul Horowitz",
                    "summary": "Line 1\nLine 2",
                    "tags": ["electronics", "reference"],
                },
            },
        )
    ).json()
    book_edit = await client.get(f"/items/{book['id']}?edit=1")
    assert book_edit.status_code == 200
    assert f'id="detail-edit-attr-summary-{book["id"]}"' in book_edit.text
    assert 'data-attr-type="multiline"' in book_edit.text
    assert "Line 1\nLine 2" in book_edit.text
    assert "electronics, reference" in book_edit.text
