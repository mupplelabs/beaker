from __future__ import annotations

import struct
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, Role, StockTransaction, TransactionReason, User
from app.routers import domain_plugins
from app.services import (
    AuthService,
    CategoryResolverService,
    InventoryService,
    get_i18n_service,
    get_plugin_loader_service,
)
from app.services.literature_service import LiteratureLookupService, normalize_isbn
from plugins.filament.schema import (
    apply_consumption,
    compute_net_weight,
    is_valid_ean,
    lookup_ean,
    parse_bambu_tag,
    parse_openspool,
    parse_rfid_payload,
)


# ----------------------------------------------------------------------------- pure logic (#28)
def test_net_weight_and_consumption() -> None:
    assert compute_net_weight(1230, 230) == 1000.0
    assert compute_net_weight(200, 230) == 0.0
    assert apply_consumption(1000, 25) == 975.0
    assert apply_consumption(10, 50) == 0.0
    with pytest.raises(ValueError):
        compute_net_weight(-1, 10)


def test_ean_validation_and_lookup() -> None:
    assert is_valid_ean("4260558180012")
    assert not is_valid_ean("4260558180013")
    hit = lookup_ean("8594207480045")
    assert hit["source"] == "local_db" and hit["attributes"]["material"] == "PETG"
    heur = lookup_ean("4006381333931", hint_text="Acme PETG Red 1.75mm 750g")
    assert heur["source"] == "heuristic"
    assert heur["attributes"]["material"] == "PETG"
    assert heur["attributes"]["net_weight_g"] == 750
    assert lookup_ean("123")["valid"] is False


def test_openspool_json_and_ndef_bytes() -> None:
    js = '{"protocol":"openspool","version":"1.0","brand":"Prusament","type":"PETG","color_hex":"ff8800","min_temp":"230","max_temp":"250"}'
    parsed = parse_openspool(js)
    assert parsed and parsed["attributes"]["material"] == "PETG"
    assert parsed["attributes"]["color_hex"] == "#FF8800"
    assert parsed["attributes"]["temp_nozzle"] == "230-250"
    ndef = b"\xd2\x10\x1fapplication/json" + js.encode()
    assert parse_rfid_payload(ndef)["format"] == "openspool"
    assert parse_openspool('{"protocol":"other"}') is None


def test_bambu_uid_and_blocks() -> None:
    uid_only = parse_rfid_payload("04:a1:b2:c3")
    assert uid_only["format"] == "bambu_uid"
    assert uid_only["attributes"]["rfid_uid"] == "04A1B2C3"
    b1 = b"A00-K0\x00\x00" + b"GFG00\x00\x00\x00"
    b2 = b"PETG".ljust(16, b"\x00")
    b5 = bytes.fromhex("FF0000FF") + struct.pack("<H", 1000) + b"\x00\x00" + struct.pack("<f", 1.75) + b"\x00" * 4
    b6 = b"\x00" * 6 + struct.pack("<H", 70) + struct.pack("<HH", 260, 230) + b"\x00" * 4
    res = parse_bambu_tag("04A1B2C3", {1: b1.hex(), 2: b2.hex(), 5: b5.hex(), 6: b6.hex()})
    a = res["attributes"]
    assert (a["material"], a["color_hex"], a["net_weight_g"], a["diameter_mm"]) == ("PETG", "#FF0000", 1000.0, 1.75)
    assert a["temp_nozzle"] == "230-260" and a["temp_bed"] == "70" and a["brand"] == "Bambu Lab"
    assert parse_rfid_payload("garbage")["format"] == "unknown"


def test_plugins_discovered_with_locales() -> None:
    p = get_plugin_loader_service()
    p.reload_plugins()
    assert p.get_plugin("filament") and p.get_plugin("literature")
    keys = [c["key"] for c in p.get_table_columns("filament")]
    assert "color_hex" in keys and "net_weight_g" in keys
    assert "isbn" in [c["key"] for c in p.get_table_columns("literature")]
    i18n = get_i18n_service()
    i18n.reload()
    assert i18n.make_translator("de")("plugins.literature.on_shelf") == "Im Regal"


# ----------------------------------------------------------------------------- ISBN lookup (#30)
def test_isbn_normalization() -> None:
    assert normalize_isbn("0-306-40615-2") == "9780306406157"
    assert normalize_isbn("978-3-16-148410-0") == "9783161484100"
    assert normalize_isbn("9783161484101") is None
    assert normalize_isbn("abc") is None


async def test_isbn_lookup_openlibrary_cache_and_google_fallback(tmp_path: Path) -> None:
    calls: list[str] = []

    async def fetch_json(url: str, params: dict[str, str]):
        calls.append(url)
        if "openlibrary" in url:
            if params["bibkeys"].endswith("9780306406157"):
                return {
                    "ISBN:9780306406157": {
                        "title": "Test Book",
                        "authors": [{"name": "A. Author"}, {"name": "B. Writer"}],
                        "publishers": [{"name": "ACME Press"}],
                        "publish_date": "March 3, 1999",
                        "number_of_pages": 321,
                        "languages": [{"key": "/languages/eng"}],
                        "cover": {"large": "https://example.test/c.jpg"},
                    }
                }
            return {}
        return {
            "items": [
                {"volumeInfo": {"title": "Fallback", "authors": ["G. Author"], "publishedDate": "2010-05", "pageCount": 99, "language": "de"}}
            ]
        }

    async def fetch_bytes(url: str):
        return b"\xff\xd8" + b"x" * 600

    svc = LiteratureLookupService(
        fetch_json=fetch_json, fetch_bytes=fetch_bytes, cache_dir=tmp_path / "c", covers_dir=tmp_path / "cv"
    )
    meta = await svc.lookup("0-306-40615-2")
    assert meta and meta["title"] == "Test Book" and meta["source"] == "openlibrary"
    assert meta["authors"] == ["A. Author", "B. Writer"] and meta["year"] == "1999"
    assert meta["pages"] == 321 and meta["language"] == "eng" and meta["publisher"] == "ACME Press"
    assert (tmp_path / "cv" / "9780306406157.jpg").exists()

    n = len(calls)
    again = await svc.lookup("9780306406157")
    assert again and again["cached"] is True and len(calls) == n

    fb = await svc.lookup("9783161484100")
    assert fb and fb["source"] == "googlebooks" and fb["year"] == "2010"
    assert LiteratureLookupService.to_item_attributes(fb)["author"] == "G. Author"


async def test_isbn_lookup_offline_returns_none(tmp_path: Path) -> None:
    async def boom(url: str, params: dict[str, str]):
        raise ConnectionError("offline")

    svc = LiteratureLookupService(fetch_json=boom, cache_dir=tmp_path / "c", covers_dir=tmp_path / "cv")
    assert await svc.lookup("9783161484100") is None
    assert await svc.lookup("not-an-isbn") is None


# ----------------------------------------------------------------------------- integration
async def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_mode: str):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'b3b.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
        users = {}
        for name in ("alice", "bob", "carol"):
            u = User(
                username=name,
                display_name=name.title(),
                role_id=roles["maintainer" if name == "carol" else "member"].id,
                password_hash=AuthService.hash_secret("pass"),
                is_active=True,
            )
            session.add(u)
            users[name] = u
        await session.commit()
        for u in users.values():
            await session.refresh(u)
        loc = await InventoryService.create_location(session, name="Shelf 1")
        spool = await InventoryService.create_item(
            session,
            name="Prusament PETG Black",
            plugin_type="filament",
            unit="g",
            user_id=users["alice"].id,
            storage_location_id=loc.id,
            initial_quantity=1000,
            attributes={"material": "PETG", "color_hex": "#101010", "tare_weight_g": 230, "net_weight_g": 1000, "diameter_mm": 1.75},
        )
        book = await InventoryService.create_item(
            session,
            name="The Art of Electronics",
            plugin_type="literature",
            unit="pcs",
            user_id=users["alice"].id,
            storage_location_id=loc.id,
            initial_quantity=1,
            attributes={"isbn": "9780521809269", "author": "Horowitz"},
        )
        ids = {"spool": spool.id, "book": book.id, **{k: v.id for k, v in users.items()}}
    app = create_app()
    return app, ids, factory


@pytest.fixture()
async def disabled_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, ids, factory = await _env(tmp_path, monkeypatch, "disabled")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        yield c, ids, factory
    await dispose_engine()
    get_settings.cache_clear()


@pytest.fixture()
async def rbac_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    app, ids, factory = await _env(tmp_path, monkeypatch, "local")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        yield c, ids, factory
    await dispose_engine()
    get_settings.cache_clear()


async def _qty_and_attrs(factory, item_id: int):
    async with factory() as s:
        summary = await InventoryService.get_item_summary(s, item_id)
        return summary.total_quantity, dict(summary.item.attributes)


async def test_kiosk_consume_and_weigh(disabled_env) -> None:
    c, ids, factory = disabled_env
    for g, expected in ((10, 990), (25, 965), (50, 915)):
        r = await c.post(f"/items/{ids['spool']}/filament/consume", data={"grams": g}, headers={"HX-Request": "true"})
        assert r.status_code == 200
        assert (await _qty_and_attrs(factory, ids["spool"]))[0] == expected
    assert "data-consume-grams" in r.text and "color-dot" in r.text

    r = await c.post(f"/items/{ids['spool']}/filament/weigh", data={"gross_g": 1030.0})
    assert r.status_code == 303
    qty, attrs = await _qty_and_attrs(factory, ids["spool"])
    assert qty == 800 and attrs["net_weight_g"] == 800 and attrs["gross_weight_g"] == 1030

    async with factory() as s:
        txs = (await s.execute(select(StockTransaction).where(StockTransaction.item_id == ids["spool"]))).scalars().all()
        assert any(t.reason == TransactionReason.USAGE and t.delta == -50 for t in txs)

    # consume more than remaining clamps at 0; invalid grams rejected
    await c.post(f"/items/{ids['spool']}/filament/consume", data={"grams": 5000})
    assert (await _qty_and_attrs(factory, ids["spool"]))[0] == 0
    assert (await c.post(f"/items/{ids['spool']}/filament/consume", data={"grams": -5})).status_code == 422


async def test_weigh_requires_tare(disabled_env) -> None:
    c, ids, factory = disabled_env
    async with factory() as s:
        it = await s.get(Item, ids["spool"])
        it.attributes = {k: v for k, v in it.attributes.items() if k != "tare_weight_g"}
        s.add(it)
        await s.commit()
    r = await c.post(f"/items/{ids['spool']}/filament/weigh", data={"gross_g": 900})
    assert r.status_code == 400


async def test_filament_api_and_inventory_ui(disabled_env) -> None:
    c, ids, _ = disabled_env
    r = await c.get("/api/v1/filament/ean/8594207480045")
    assert r.json()["attributes"]["brand"] == "Prusament"
    r = await c.post("/api/v1/filament/rfid/parse", json={"payload": '{"protocol":"openspool","type":"ASA","brand":"X","color_hex":"00ff00"}'})
    assert r.json()["attributes"]["material"] == "ASA"
    inv = await c.get("/inventory?domain=filament")
    assert inv.status_code == 200
    assert "Prusament PETG Black" in inv.text and 'class="color-dot"' in inv.text
    drawer = await c.get(f"/items/{ids['spool']}/drawer")
    assert "data-filament-controls" in drawer.text and "/filament/weigh" in drawer.text


async def test_isbn_endpoint_with_mock(disabled_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, _, _ = disabled_env

    async def fetch_json(url: str, params: dict[str, str]):
        return {"items": [{"volumeInfo": {"title": "Mocked", "authors": ["Z"], "publishedDate": "2001"}}]} if "google" in url else {}

    async def no_bytes(url: str):
        return None

    svc = LiteratureLookupService(fetch_json=fetch_json, fetch_bytes=no_bytes, cache_dir=tmp_path / "k", covers_dir=tmp_path / "cv")
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: svc)
    ok = await c.get("/api/v1/literature/isbn/978-3-16-148410-0")
    assert ok.status_code == 200 and ok.json()["attributes"]["author"] == "Z"
    assert (await c.get("/api/v1/literature/isbn/9783161484101")).status_code == 422
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: LiteratureLookupService(fetch_json=no_bytes, cache_dir=tmp_path / "k2"))
    assert (await c.get("/api/v1/literature/isbn/9780306406157")).status_code == 404


async def test_lend_return_workflow_and_audit(disabled_env) -> None:
    c, ids, factory = disabled_env
    inv = await c.get("/inventory?domain=literature")
    assert 'data-lending-status="lent"' not in inv.text
    assert 'data-lending-action="borrow"' in inv.text

    r = await c.post(f"/items/{ids['book']}/literature/lend", data={"borrower_id": str(ids["bob"])}, headers={"HX-Request": "true"})
    assert r.status_code == 200 and "Lent to Bob" in r.text
    inv = await c.get("/inventory?domain=literature")
    assert 'data-lending-status="lent"' in inv.text and "Lent to Bob" in inv.text
    assert (await c.post(f"/items/{ids['book']}/literature/lend", data={})).status_code == 409

    r = await c.post(f"/items/{ids['book']}/literature/return", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "On the shelf" in r.text
    assert (await c.post(f"/items/{ids['book']}/literature/return")).status_code == 409

    async with factory() as s:
        notes = [t.note for t in (await s.execute(select(StockTransaction).where(StockTransaction.item_id == ids["book"]))).scalars()]
        assert any(n and n.startswith("[lend]") and "Bob" in n for n in notes)
        assert any(n and n.startswith("[return]") for n in notes)
        assert (await s.get(Item, ids["book"])).lent_to_user_id is None


async def test_lending_rbac(rbac_env) -> None:
    c, ids, _ = rbac_env
    book = ids["book"]
    # guest: no item:lend
    c.cookies.clear()
    assert (await c.post(f"/items/{book}/literature/lend", data={})).status_code == 403
    # member alice borrows for herself
    c.cookies.set("beaker_user", "alice")
    r = await c.post(f"/items/{book}/literature/lend", data={})
    assert r.status_code == 303
    # member bob may not return alice's book
    c.cookies.set("beaker_user", "bob")
    assert (await c.post(f"/items/{book}/literature/return")).status_code == 403
    # maintainer carol (location:manage) can
    c.cookies.set("beaker_user", "carol")
    assert (await c.post(f"/items/{book}/literature/return")).status_code in (200, 303)
    # guest cannot consume filament either
    c.cookies.clear()
    assert (await c.post(f"/items/{ids['spool']}/filament/consume", data={"grams": 10})).status_code == 403
