from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.schemas.llm import LLMCaptureResult
from app.services import AuthService, InventoryService


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    session_factory = get_session_factory()
    async with session_factory() as session:
        await AuthService.bootstrap_defaults(session)
        await InventoryService.bootstrap_starter_taxonomy(session)

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await dispose_engine()
    get_settings.cache_clear()


async def test_health_wal_and_zero_partlens_dependency(client: AsyncClient) -> None:
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "ok"
    assert payload["journal_mode"].lower() == "wal"
    assert payload["auth_mode"] == "disabled"
    assert payload["partlens_enabled"] is False
    assert payload["user"] == "system"


async def test_argon2id_hashing() -> None:
    hashed = AuthService.hash_secret("482910")
    assert hashed.startswith("$argon2id$")
    assert AuthService.verify_secret(hashed, "482910") is True
    assert AuthService.verify_secret(hashed, "000000") is False


async def test_bilingual_kiosk_ui_and_offline_assets(client: AsyncClient) -> None:
    # Default English
    en_resp = await client.get("/")
    assert en_resp.status_code == 200
    html_en = en_resp.text
    assert "Workshop Inventory" in html_en
    # Ensure zero external CDN links in rendered HTML
    assert "https://unpkg.com" not in html_en
    assert "https://cdn." not in html_en
    assert "/static/vendor/htmx.min.js" in html_en
    assert "/static/vendor/alpine.min.js" in html_en
    assert "/static/vendor/html5-qrcode.min.js" in html_en

    # Switch to German via cookie endpoint
    lang_resp = await client.get("/lang/de?next=/", follow_redirects=False)
    assert lang_resp.status_code == 303
    assert "beaker_locale=de" in lang_resp.headers.get("set-cookie", "")

    client.cookies.set("beaker_locale", "de")
    de_resp = await client.get("/")
    assert de_resp.status_code == 200
    assert "Werkstatt-Inventar" in de_resp.text
    client.cookies.clear()

    # Verify all locally bundled static assets & main views return HTTP 200
    for asset in (
        "/static/css/beaker.css",
        "/static/js/beaker.js",
        "/static/js/resistor_tool.js",
        "/static/vendor/htmx.min.js",
        "/static/vendor/alpine.min.js",
        "/static/vendor/html5-qrcode.min.js",
        "/locations",
        "/items/capture",
        "/restock",
        "/admin/data",
    ):
        asset_resp = await client.get(asset)
        assert asset_resp.status_code == 200, f"Failed to load {asset}"


async def test_locations_hierarchy_qr_scan_and_print_label(client: AsyncClient) -> None:
    # Create parent rack and child bin
    rack_resp = await client.post("/api/locations", json={"name": "Rack A"})
    assert rack_resp.status_code == 201
    rack = rack_resp.json()
    assert rack["code"] == f"BKR:LOC:{rack['id']}"

    bin_resp = await client.post(
        "/api/locations",
        json={"name": "Bin 14", "parent_id": rack["id"], "description": "SMD Passives"},
    )
    assert bin_resp.status_code == 201
    bin_data = bin_resp.json()
    assert bin_data["breadcrumb"] == "Rack A › Bin 14"

    # Resolve QR scan payload BKR:LOC:<id>
    qr_resolve = await client.get("/api/qr/resolve", params={"code": bin_data["code"]})
    assert qr_resolve.status_code == 200
    assert qr_resolve.json()["redirect_url"] == f"/locations/{bin_data['id']}"

    # Render QR SVG & print label view
    svg_resp = await client.get("/api/qr/svg", params={"payload": bin_data["code"]})
    assert svg_resp.status_code == 200
    assert "<svg" in svg_resp.text

    loc_page = await client.get(f"/locations/{bin_data['id']}")
    assert loc_page.status_code == 200
    assert "Rack A › Bin 14" in loc_page.text

    print_page = await client.get("/labels/print", params={"type": "location", "id": bin_data["id"]})
    assert print_page.status_code == 200
    assert bin_data["code"] in print_page.text


async def test_text_llm_contract_review_and_new_category_flow(client: AsyncClient) -> None:
    mock_llm_json = {
        "suggested_name": "ESP32-WROOM-32D",
        "description": "Wi-Fi + Bluetooth + BLE MCU module, 4MB Flash",
        "category_path": ["Electronics", "Microcontrollers", "ESP32"],
        "is_new_category": True,
        "suggested_unit": "pcs",
        "attributes": {
            "manufacturer": "Espressif",
            "mpn": "ESP32-WROOM-32D",
            "package": "SMD-38",
            "footprint": "ESP32-WROOM-32",
            "voltage": "3.3V",
        },
        "ocr_text": "ESP32-WROOM-32D",
        "confidence": 0.94,
    }

    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        new=AsyncMock(return_value=mock_llm_json),
    ):
        api_resp = await client.post(
            "/api/ai/capture-text",
            json={"prompt_text": "ESP32-WROOM-32D 4MB Flash", "target_language": "en"},
        )
        assert api_resp.status_code == 200
        data = api_resp.json()
        validated = LLMCaptureResult.model_validate(data["result"])
        assert validated.suggested_name == "ESP32-WROOM-32D"
        assert validated.is_new_category is True
        assert data["used_fallback"] is False

        # Verify HTMX split-screen review partial highlights New Category and omits PartLens export
        review_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "ESP32-WROOM-32D 4MB Flash", "storage_location_id": ""},
        )
        assert review_resp.status_code == 200
        assert "New Category Path Proposed" in review_resp.text
        assert "ingest-annotated" not in review_resp.text


async def test_stock_adjustments_and_restock_workflow(client: AsyncClient) -> None:
    loc_resp = await client.post("/api/locations", json={"name": "Bench Drawer 1"})
    loc_id = loc_resp.json()["id"]

    item_resp = await client.post(
        "/api/items",
        json={
            "name": "100nF 50V X7R 0805",
            "category_path": ["Electronics", "Capacitors"],
            "unit": "pcs",
            "min_quantity": 10,
            "storage_location_id": loc_id,
            "initial_quantity": 12,
            "attributes": {"value": "100nF", "package": "0805", "voltage": "50V"},
        },
    )
    assert item_resp.status_code == 201
    item_id = item_resp.json()["id"]
    assert item_resp.json()["restock_status"] == "OK"

    # Deduct 3 pcs -> total becomes 9 <= min_quantity (10) -> triggers restock NEEDED
    adj_resp = await client.post(
        f"/api/items/{item_id}/stock",
        json={"storage_location_id": loc_id, "delta": -3},
    )
    assert adj_resp.status_code == 200
    assert adj_resp.json()["total_quantity"] == 9.0
    assert adj_resp.json()["restock_status"] == "NEEDED"

    # Check Restock list & mark ORDERED with supplier note
    restock_list = await client.get("/api/restock")
    assert len(restock_list.json()) == 1

    status_resp = await client.post(
        f"/api/restock/{item_id}/status",
        json={"restock_status": "ORDERED", "restock_note": "LCSC #2026-99"},
    )
    assert status_resp.status_code == 200
    assert status_resp.json()["restock_status"] == "ORDERED"

    csv_resp = await client.get("/api/restock/export.csv")
    assert csv_resp.status_code == 200
    assert "100nF 50V X7R 0805" in csv_resp.text
    assert "LCSC #2026-99" in csv_resp.text

    # Receive 50 pcs -> increments stock to 59 and resets restock_status to OK
    recv_resp = await client.post(
        f"/api/restock/{item_id}/receive",
        json={"quantity": 50, "storage_location_id": loc_id},
    )
    assert recv_resp.status_code == 200
    assert recv_resp.json()["total_quantity"] == 59.0
    assert recv_resp.json()["restock_status"] == "OK"


async def test_offline_footprints_backup_zip_and_csv_import(client: AsyncClient) -> None:
    # Offline footprint search
    fp_resp = await client.get("/api/footprints/search", params={"q": "0805", "group": "resistor"})
    assert fp_resp.status_code == 200
    fp_data = fp_resp.json()
    assert fp_data["total_indexed"] >= 0

    # Two-step CSV import with column-mapping preview
    csv_content = (
        "Part Name,Qty,Min Qty,Bin,Value,Package,MPN\n"
        "NE555P Timer,25,5,Rack B > Bin 3,555,DIP-8,NE555P\n"
        "4.7k Resistor,100,20,Rack B > Bin 4,4.7kΩ,0805,RC0805FR-074K7L\n"
    ).encode("utf-8")

    preview_resp = await client.post(
        "/api/import/csv/preview",
        files={"file": ("parts.csv", io.BytesIO(csv_content), "text/csv")},
    )
    assert preview_resp.status_code == 200
    preview_json = preview_resp.json()
    assert preview_json["total_rows"] == 2
    token = preview_json["token"]
    mapping = preview_json["suggested_mapping"]
    assert mapping["Part Name"] == "name"
    assert mapping["Qty"] == "quantity"
    assert mapping["Bin"] == "location"

    confirm_resp = await client.post(
        "/api/import/csv/confirm",
        json={"token": token, "mapping": mapping},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json() == {"imported": 2, "skipped": 0}

    # Verify imported items appear in search & JSON export
    items_resp = await client.get("/api/items", params={"q": "NE555P"})
    assert len(items_resp.json()) == 1
    assert items_resp.json()[0]["total_quantity"] == 25.0

    # Create online SQLite + uploads ZIP backup and verify archive integrity
    bkp_resp = await client.post("/api/backups/create")
    assert bkp_resp.status_code == 200
    bkp_info = bkp_resp.json()
    dl_resp = await client.get(bkp_info["download_url"])
    assert dl_resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(dl_resp.content), "r") as zf:
        names = zf.namelist()
        assert "beaker.db" in names
        assert "manifest.json" in names
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["has_sqlite_snapshot"] is True
