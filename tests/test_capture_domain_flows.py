from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import AiUsageLog, Item
from app.routers import domain_plugins
from app.services import AuthService, CategoryResolverService, InventoryService
from app.services.literature_service import LiteratureLookupService
from app.services.llm_service import LLMService


@pytest.fixture()
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'capture_flows.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "de")
    get_settings.cache_clear()

    async def _no_llm(*_a, **_kw):
        raise AssertionError("LLM must not be called")

    for name in ("capture_from_text", "capture_multimodal", "call_structured_json"):
        monkeypatch.setattr(LLMService, name, _no_llm, raising=False)

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await CategoryResolverService.seed_all_plugins(session)
        loc = await InventoryService.create_location(session, name="Regal F1")
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as c:
        yield c, factory, loc.id, tmp_path
    await dispose_engine()
    get_settings.cache_clear()


def _visible(html: str, section: str) -> bool:
    m = re.search(rf'<div\s[^>]*data-domain-section="{section}"[^>]*>', html)
    assert m, f"section {section} missing"
    return 'style="display: none;"' not in m.group(0)


@pytest.mark.parametrize(
    "domain,vision,autollm,filament,literature",
    [
        ("electronics", True, True, False, False),
        ("fasteners", True, False, False, False),
        ("filament", False, False, True, False),
        ("literature", False, False, False, True),
    ],
)
async def test_capture_renders_domain_sections(env, domain, vision, autollm, filament, literature) -> None:
    c, *_ = env
    r = await c.get(f"/items/capture?domain={domain}")
    assert r.status_code == 200
    html = r.text
    assert f'data-capture-domain="{domain}"' in html
    assert _visible(html, "vision") is vision
    assert _visible(html, "vision-tabs") is vision
    assert _visible(html, "electronics-autollm") is autollm
    assert _visible(html, "filament") is filament
    assert _visible(html, "literature") is literature
    # Flow-specific controls are present for client-side switching
    assert 'id="capture-filament-form"' in html and 'action="/items/capture/filament"' in html
    assert 'id="filament-ean-input"' in html and 'id="filament-rfid-input"' in html
    assert 'id="capture-literature-form"' in html and 'data-testid="literature-isbn-lookup-btn"' in html
    assert 'data-testid="literature-manual-link"' in html


async def test_sidebar_has_no_phase3_badges(env) -> None:
    c, *_ = env
    html = (await c.get("/inventory?domain=filament")).text
    assert "phase-pill\">Phase 3<" not in html
    assert "/inventory?domain=literature" in html


async def test_filament_save_via_rfid_prefill_without_llm(env) -> None:
    c, factory, loc_id, _ = env
    rfid = await c.post(
        "/api/v1/filament/rfid/parse",
        json={"payload": '{"protocol":"openspool","type":"PETG","brand":"Prusament","color_hex":"ff8800","min_temp":230,"max_temp":250}'},
    )
    a = rfid.json()["attributes"]
    ean = (await c.get("/api/v1/filament/ean/8594207480045")).json()
    r = await c.post(
        "/items/capture/filament",
        data={
            "brand": a["brand"],
            "material": a["material"],
            "color_name": "Orange",
            "color_hex": a["color_hex"],
            "diameter_mm": "1.75",
            "tare_weight_g": "230",
            "gross_weight_g": "1180",
            "temp_nozzle": a["temp_nozzle"],
            "temp_bed": "80",
            "ean": ean["ean"],
            "rfid_uid": "04:A1:B2:C3",
            "storage_location_id": str(loc_id),
        },
    )
    assert r.status_code == 303 and r.headers["location"].startswith("/items/")
    item_id = int(r.headers["location"].split("/")[2].split("?")[0])
    async with factory() as s:
        summary = await InventoryService.get_item_summary(s, item_id)
        it = summary.item
        assert it.plugin_type == "filament" and it.unit == "g"
        assert it.name == "Prusament PETG Orange 1.75 mm"
        assert summary.total_quantity == 950
        assert it.attributes["net_weight_g"] == 950 and it.attributes["color_hex"] == "#FF8800"
        assert it.attributes["rfid_uid"] == "04A1B2C3" and it.attributes["ean"] == "8594207480045"
        assert "PETG" in summary.category_path
        assert (await s.execute(select(func.count(AiUsageLog.id)))).scalar_one() == 0


async def test_filament_save_validation(env) -> None:
    c, *_ = env
    assert (await c.post("/items/capture/filament", data={"material": "PLA"})).status_code == 422
    assert (await c.post("/items/capture/filament", data={"material": "WOOD", "net_weight_g": "500"})).status_code == 422
    r = await c.post("/items/capture/filament", data={"material": "pla", "net_weight_g": "500"}, headers={"HX-Request": "true"})
    assert r.status_code == 204 and r.headers["HX-Redirect"].startswith("/items/")
    parsed = (await c.get("/api/v1/filament/parse-text", params={"text": "ASA black 2.85mm 750g"})).json()
    assert parsed["attributes"]["material"] == "ASA" and parsed["attributes"]["diameter_mm"] == 2.85


async def test_literature_isbn_lookup_and_save_without_llm(env, monkeypatch: pytest.MonkeyPatch) -> None:
    c, factory, loc_id, tmp_path = env

    async def fetch_json(url: str, params: dict[str, str]):
        if "openlibrary" in url:
            return {
                "ISBN:9780306406157": {
                    "title": "Practical Electronics",
                    "authors": [{"name": "P. Scherz"}],
                    "publishers": [{"name": "McGraw-Hill"}],
                    "publish_date": "2016",
                    "number_of_pages": 1250,
                    "cover": {"large": "https://example.test/c.jpg"},
                }
            }
        return {}

    async def fetch_bytes(url: str):
        return b"\xff\xd8" + b"x" * 800

    svc = LiteratureLookupService(fetch_json=fetch_json, fetch_bytes=fetch_bytes, cache_dir=tmp_path / "isbn")
    monkeypatch.setattr(domain_plugins, "get_literature_lookup_service", lambda: svc)

    meta = (await c.get("/api/v1/literature/isbn/0306406152")).json()
    assert meta["title"] == "Practical Electronics" and meta["cover_local_url"] == "/uploads/covers/9780306406157.jpg"

    r = await c.post(
        "/items/capture/literature",
        data={
            "title": meta["title"],
            "isbn": meta["isbn"],
            "author": meta["attributes"]["author"],
            "publisher": meta["attributes"]["publisher"],
            "year": meta["attributes"]["year"],
            "pages": str(meta["attributes"]["pages"]),
            "cover_path": meta["cover_path"],
            "storage_location_id": str(loc_id),
        },
    )
    assert r.status_code == 303
    item_id = int(r.headers["location"].split("/")[2].split("?")[0])
    async with factory() as s:
        it = await s.get(Item, item_id)
        assert it.plugin_type == "literature" and it.name == "Practical Electronics"
        assert it.attributes["isbn"] == "9780306406157" and it.attributes["pages"] == 1250
        assert it.image_path == "/uploads/covers/9780306406157.jpg"
        assert (await s.execute(select(func.count(AiUsageLog.id)))).scalar_one() == 0

    # Manual entry without ISBN; path traversal in cover_path is ignored; bad ISBN rejected
    r = await c.post("/items/capture/literature", data={"title": "Workshop Notes", "cover_path": "../beaker.db"})
    assert r.status_code == 303
    async with factory() as s:
        it = (await s.execute(select(Item).where(Item.name == "Workshop Notes"))).scalar_one()
        assert it.image_path is None and "isbn" not in it.attributes
    assert (await c.post("/items/capture/literature", data={"title": "X", "isbn": "123"})).status_code == 422


async def test_capture_literature_section_stays_inside_multimodal_card(env) -> None:
    """Regression: stray closing </div> in filament flow must not pop literature out of multimodalCapture()."""
    from html.parser import HTMLParser

    c, *_ = env
    r = await c.get("/items/capture")
    assert r.status_code == 200

    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    stack: list[tuple[str, str]] = []
    mismatches: list[tuple[str, tuple[int, int]]] = []
    lit_inside_card = False

    class _Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            nonlocal lit_inside_card
            if tag in void:
                return
            d = dict(attrs)
            cls = d.get("class", "")
            if d.get("data-testid") == "capture-literature-section":
                lit_inside_card = any(t == "section" and "capture-step1-card" in c_ for t, c_ in stack)
            stack.append((tag, cls))

        def handle_endtag(self, tag):
            if tag in void:
                return
            if not stack or stack[-1][0] != tag:
                mismatches.append((tag, self.getpos()))
            else:
                stack.pop()

    _Parser().feed(r.text)
    assert mismatches == []
    assert lit_inside_card is True


@pytest.mark.parametrize("domain", ["electronics", "fasteners", "filament", "literature"])
async def test_inventory_domain_preserves_domain_in_capture_links(env, domain: str) -> None:
    """Switching from an inventory domain to capture mode pre-selects that domain."""
    c, *_ = env
    inv = await c.get(f"/inventory?domain={domain}")
    assert inv.status_code == 200
    expected_href = f"/items/capture?domain={domain}"
    assert f'href="{expected_href}"' in inv.text
    assert re.search(
        rf'<a\s[^>]*href="{re.escape(expected_href)}"[^>]*id="topbar-capture-btn"',
        inv.text,
    )
    assert re.search(
        rf'<a\s[^>]*href="{re.escape(expected_href)}"[^>]*class="sidebar-link',
        inv.text,
    )

    cap = await c.get(expected_href)
    assert cap.status_code == 200
    assert f'data-capture-domain="{domain}"' in cap.text
    assert re.search(
        rf'<button[^>]*data-testid="capture-step1-domain-{re.escape(domain)}"[^>]*class="capture-domain-pill is-active"',
        cap.text,
    )
