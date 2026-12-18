from __future__ import annotations

import base64
import io
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import ExportStatus, Item, PartLensExportQueue, Role, User
from app.services import SECRET_MASK, AuthService, ImageService, InventoryService


def _make_png_bytes(width: int = 2200, height: int = 1100, color: tuple[int, int, int, int] = (20, 120, 200, 255)) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_multimodal_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    monkeypatch.setenv("SECRET_KEY", "multimodal-test-secret")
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


def test_image_service_resizes_and_compresses_rgba_png_to_max_1600_jpeg() -> None:
    oversized_png = _make_png_bytes(2400, 1800, (40, 180, 90, 180))
    processed = ImageService.normalize_and_compress(oversized_png)

    assert processed.width == 1600
    assert processed.height == 1200
    assert processed.mime_type == "image/jpeg"
    assert processed.jpeg_bytes[:2] == b"\xff\xd8"
    assert processed.size_kb > 0


async def test_multimodal_capture_review_and_confirm_saves_image_without_partlens(
    client: AsyncClient,
) -> None:
    # 1. Verify /items/capture renders mobile camera, file upload, and live webcam controls
    cap_page = await client.get("/items/capture")
    assert cap_page.status_code == 200
    assert 'capture="environment"' in cap_page.text
    assert 'name="camera_image"' in cap_page.text
    assert 'name="upload_image"' in cap_page.text
    assert 'name="webcam_image_base64"' in cap_page.text

    # 2. Upload oversized PNG without text prompt -> Vision-LLM receives <=1600px JPEG bytes
    received_media: dict[str, object] = {}

    async def _fake_openai_vision(
        _sys: str,
        _usr: str,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout_seconds: float | None = None,
        image_bytes: bytes | None = None,
        mime_type: str = "image/jpeg",
    ):
        received_media["bytes"] = image_bytes
        received_media["mime"] = mime_type
        return {
            "suggested_name": "NE555P Precision Timer",
            "description": "Single precision bipolar timer IC",
            "category_path": ["Electronics", "Integrated Circuits (ICs)", "Timers"],
            "is_new_category": True,
            "suggested_unit": "pcs",
            "attributes": {
                "manufacturer": "Texas Instruments",
                "mpn": "NE555P",
                "package": "DIP-8",
                "voltage": "4.5V - 16V",
            },
            "ocr_text": "TI NE555P 24A9",
            "confidence": 0.93,
        }

    png_bytes = _make_png_bytes(2200, 1100)
    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_fake_openai_vision):
        analyze_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"camera_image": ("ne555_photo.png", png_bytes, "image/png")},
        )

    assert analyze_resp.status_code == 200
    sent_bytes = received_media.get("bytes")
    assert isinstance(sent_bytes, bytes)
    with Image.open(io.BytesIO(sent_bytes)) as checked:
        assert checked.format == "JPEG"
        assert checked.size == (1600, 800)

    review_html = analyze_resp.text
    assert "NE555P Precision Timer" in review_html
    assert "TI NE555P 24A9" in review_html
    assert "1600×800 px" in review_html
    assert "/uploads/staged_" in review_html
    # Offline footprint resolver maps DIP-8 -> Package_DIP:DIP-8*
    assert "Package_DIP:DIP-8" in review_html
    # Zero-Dependency Rule: PartLens export checkbox strictly absent when PARTLENS_ENABLED=false
    assert "contribute_to_partlens" not in review_html

    # Extract staged_image_url from hidden input
    marker = 'name="staged_image_url" value="'
    start = review_html.index(marker) + len(marker)
    end = review_html.index('"', start)
    staged_url = review_html[start:end]
    assert staged_url.startswith("/uploads/staged_")

    # 3. Confirm & Save in Split-Screen Review -> promotes staged image to /uploads/item_*.jpg
    create_resp = await client.post(
        "/items/create",
        data={
            "name": "NE555P Precision Timer",
            "description": "Single precision bipolar timer IC",
            "category_path_str": "Electronics > Integrated Circuits (ICs) > Timers",
            "approve_new_category": "true",
            "unit": "pcs",
            "min_quantity": "5",
            "initial_quantity": "15",
            "attr_package": "DIP-8",
            "attr_footprint": "Package_DIP:DIP-8_W7.62mm",
            "attr_mpn": "NE555P",
            "attr_manufacturer": "Texas Instruments",
            "attr_voltage": "4.5V - 16V",
            "staged_image_url": staged_url,
            "ocr_text": "TI NE555P 24A9",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    item_url = create_resp.headers["location"]

    detail_resp = await client.get(item_url)
    assert detail_resp.status_code == 200
    assert "/uploads/item_" in detail_resp.text

    session_factory = get_session_factory()
    async with session_factory() as session:
        saved_item = (await session.execute(select(Item).where(Item.name == "NE555P Precision Timer"))).scalar_one()
        assert saved_item.image_path is not None
        assert saved_item.image_path.startswith("/uploads/item_")
        resolved_disk_file = ImageService.resolve_upload_url(saved_item.image_path)
        assert resolved_disk_file is not None and resolved_disk_file.is_file()

        queue_rows = (await session.execute(select(PartLensExportQueue))).scalars().all()
        assert len(queue_rows) == 0


async def test_webcam_base64_api_and_standalone_text_capture(client: AsyncClient) -> None:
    small_png = _make_png_bytes(640, 480)
    data_url = "data:image/png;base64," + base64.b64encode(small_png).decode("ascii")

    api_resp = await client.post(
        "/api/ai/capture-multimodal",
        data={
            "webcam_image_base64": data_url,
            "prompt_text": "LM358 dual op-amp SOIC-8",
            "target_language": "en",
        },
    )
    assert api_resp.status_code == 200
    payload = api_resp.json()
    assert payload["staged_image_url"].startswith("/uploads/staged_")
    assert payload["image_meta"]["width"] == 640
    assert payload["image_meta"]["height"] == 480
    assert "LM358" in payload["result"]["suggested_name"].upper()

    # Standalone text-only capture still works without any image
    text_only_resp = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "100nF 50V 0805 X7R capacitor"},
    )
    assert text_only_resp.status_code == 200
    assert "0805" in text_only_resp.text


async def test_partlens_enabled_triggers_async_ingest_and_queue_fallback(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PARTLENS_ENABLED", "true")
    monkeypatch.setenv("PARTLENS_API_URL", "http://partlens-local.test:8100")
    monkeypatch.setenv("PARTLENS_API_KEY", "pl-test-token")
    get_settings.cache_clear()

    png_bytes = _make_png_bytes(800, 600)
    analyze_resp = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "ESP32-WROOM-32D 3.3V"},
        files={"upload_image": ("esp32.png", png_bytes, "image/png")},
    )
    assert analyze_resp.status_code == 200
    # Opt-in PartLens checkbox is rendered in the sticky bottom bar (not inside <details>) and checked by default
    assert "contribute_to_partlens" in analyze_resp.text
    sticky_bar_html = analyze_resp.text.split('class="review-sticky-bar"', 1)[1]
    assert 'id="contribute-partlens-cb"' in sticky_bar_html
    assert 'class="review-partlens-toggle"' in sticky_bar_html
    assert "checked" in sticky_bar_html.split('class="review-sticky-actions"', 1)[0]

    marker = 'name="staged_image_url" value="'
    start = analyze_resp.text.index(marker) + len(marker)
    staged_url = analyze_resp.text[start : analyze_resp.text.index('"', start)]

    # Case A: PartLens is unreachable -> item saves cleanly and sample is queued as PENDING
    with patch(
        "app.services.partlens_sync_service.PartLensSyncService._post_sample",
        side_effect=httpx.ConnectError("offline"),
    ):
        api_create = await client.post(
            "/api/items",
            json={
                "name": "ESP32-WROOM-32D",
                "category_path": ["Electronics", "Microcontrollers"],
                "attributes": {"mpn": "ESP32-WROOM-32D", "package": "SMD-38"},
                "staged_image_url": staged_url,
                "ocr_text": "ESP32-WROOM-32D",
                "contribute_to_partlens": True,
            },
        )
    assert api_create.status_code == 201
    created_id = api_create.json()["id"]

    session_factory = get_session_factory()
    async with session_factory() as session:
        q_entry = (
            await session.execute(
                select(PartLensExportQueue).where(PartLensExportQueue.item_id == created_id)
            )
        ).scalar_one()
        assert q_entry.status == ExportStatus.PENDING
        assert q_entry.retry_count == 1
        assert q_entry.payload_json["source"] == "beaker"
        assert q_entry.payload_json["label"]["ocr_text"] == "ESP32-WROOM-32D"
        assert q_entry.payload_json["bbox"] is None

    # Case B: PartLens responds 200 OK -> sample recorded as SENT
    analyze_resp2 = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "AMS1117-3.3 SOT-223"},
        files={"upload_image": ("ams1117.png", png_bytes, "image/png")},
    )
    start2 = analyze_resp2.text.index(marker) + len(marker)
    staged_url2 = analyze_resp2.text[start2 : analyze_resp2.text.index('"', start2)]

    async def _fake_ingest_ok(endpoint: str, *, headers: dict[str, str], body: dict[str, object], verify: bool = True) -> httpx.Response:
        assert endpoint.endswith("/api/dataset/sample")
        assert headers.get("Authorization") == "Bearer pl-test-token"
        assert str(body["image_base64"]).startswith("data:image/")
        assert isinstance(body["boxes"], list)
        # Every exported sample must be tagged for PartLens review
        assert "needs-review" in body["tags"]
        return httpx.Response(200, json={"status": "saved"})

    with patch(
        "app.services.partlens_sync_service.PartLensSyncService._post_sample",
        side_effect=_fake_ingest_ok,
    ):
        api_create_ok = await client.post(
            "/api/items",
            json={
                "name": "AMS1117-3.3",
                "category_path": ["Electronics", "Voltage Regulators"],
                "attributes": {"mpn": "AMS1117-3.3", "package": "SOT-223"},
                "staged_image_url": staged_url2,
                "ocr_text": "AMS1117 3.3",
                "contribute_to_partlens": True,
            },
        )
    assert api_create_ok.status_code == 201
    sent_item_id = api_create_ok.json()["id"]

    async with session_factory() as session:
        sent_entry = (
            await session.execute(
                select(PartLensExportQueue).where(PartLensExportQueue.item_id == sent_item_id)
            )
        ).scalar_one()
        assert sent_entry.status == ExportStatus.SENT
        assert sent_entry.retry_count == 0

    # Case C: User lacks dataset:contribute permission -> checkbox hidden & no export triggered
    monkeypatch.setenv("AUTH_MODE", "local")
    get_settings.cache_clear()
    async with session_factory() as session:
        limited_role = Role(
            name="creator_no_dataset",
            description="Can create items but cannot contribute datasets",
            permissions=["item:create", "stock:adjust"],
        )
        session.add(limited_role)
        await session.flush()
        member_user = User(
            username="bench_member",
            display_name="Bench Member",
            role_id=limited_role.id or 0,
            is_active=True,
        )
        session.add(member_user)
        await session.commit()

    client.cookies.set("beaker_user", "bench_member")
    analyze_member = await client.post(
        "/items/capture/analyze",
        data={"prompt_text": "BC547 NPN TO-92"},
        files={"upload_image": ("bc547.png", png_bytes, "image/png")},
    )
    assert analyze_member.status_code == 200
    assert "contribute_to_partlens" not in analyze_member.text

    start3 = analyze_member.text.index(marker) + len(marker)
    staged_url3 = analyze_member.text[start3 : analyze_member.text.index('"', start3)]
    no_sync_create = await client.post(
        "/api/items",
        json={
            "name": "BC547B",
            "attributes": {"package": "TO-92"},
            "staged_image_url": staged_url3,
            "contribute_to_partlens": True,
        },
    )
    assert no_sync_create.status_code == 201
    no_sync_id = no_sync_create.json()["id"]
    client.cookies.clear()

    async with session_factory() as session:
        skipped_entry = (
            await session.execute(
                select(PartLensExportQueue).where(PartLensExportQueue.item_id == no_sync_id)
            )
        ).scalar_one_or_none()
        assert skipped_entry is None


async def test_admin_reactive_tabs_and_htmx_in_place_updates(client: AsyncClient) -> None:
    # 1. Verify /admin renders reactive Alpine x-show + :aria-selected without hidden="until-found"
    admin_resp = await client.get("/admin")
    assert admin_resp.status_code == 200
    html = admin_resp.text
    assert "adminTabs(" in html
    assert ':aria-selected="activeTab === \'llm\' ? \'true\' : \'false\'"' in html
    assert 'x-show="activeTab === \'kiosk\'"' in html
    assert 'x-show="activeTab === \'categories\'"' in html
    assert 'x-show="activeTab === \'backup\'"' in html
    assert 'hidden="until-found"' not in html

    hx_headers = {"HX-Request": "true"}

    # 2. Save LLM settings via HTMX -> returns 200 partial immediately (no 303 page reload)
    llm_save = await client.post(
        "/admin/settings/llm",
        headers=hx_headers,
        data={
            "provider": "anthropic",
            "base_url": "http://localhost:1234/v1",
            "model": "claude-3-5-sonnet-latest",
            "api_key": "sk-ant-live-key",
        },
        follow_redirects=False,
    )
    assert llm_save.status_code == 200
    assert "LLM provider settings saved" in llm_save.text
    assert "claude-3-5-sonnet-latest" in llm_save.text
    assert SECRET_MASK in llm_save.text
    assert "sk-ant-live-key" not in llm_save.text

    # 3. Save Kiosk settings via HTMX -> returns 200 partial with updated selection immediately
    kiosk_save = await client.post(
        "/admin/settings/kiosk",
        headers=hx_headers,
        data={
            "label_default_format": "a4",
            "kiosk_default_theme": "light",
            "kiosk_default_locale": "de",
            "kiosk_auto_logout_seconds": "180",
        },
        follow_redirects=False,
    )
    assert kiosk_save.status_code == 200
    assert 'value="180"' in kiosk_save.text
    assert "<html" not in kiosk_save.text.lower()

    # 4. Create, rename, and merge categories via HTMX -> returns 200 partial immediately
    cat_create_a = await client.post(
        "/admin/categories/create",
        headers=hx_headers,
        data={"category_path_str": "Electronics > OpAmps"},
        follow_redirects=False,
    )
    assert cat_create_a.status_code == 200
    assert "OpAmps" in cat_create_a.text

    cat_create_b = await client.post(
        "/admin/categories/create",
        headers=hx_headers,
        data={"category_path_str": "Electronics > Operational Amplifiers"},
        follow_redirects=False,
    )
    assert cat_create_b.status_code == 200

    cats_json = (await client.get("/api/admin/categories")).json()
    src_cat = next(c for c in cats_json if c["name"] == "OpAmps")
    dst_cat = next(c for c in cats_json if c["name"] == "Operational Amplifiers")

    cat_rename = await client.post(
        f"/admin/categories/{dst_cat['id']}/rename",
        headers=hx_headers,
        data={"name": "Precision Op-Amps"},
        follow_redirects=False,
    )
    assert cat_rename.status_code == 200
    assert "Precision Op-Amps" in cat_rename.text

    cat_merge = await client.post(
        "/admin/categories/merge",
        headers=hx_headers,
        data={
            "source_category_id": str(src_cat["id"]),
            "target_category_id": str(dst_cat["id"]),
        },
        follow_redirects=False,
    )
    assert cat_merge.status_code == 200
    assert "OpAmps" not in cat_merge.text
    assert "Precision Op-Amps" in cat_merge.text

    # 5. Create backup via HTMX -> returns 200 partial with new archive listed immediately
    backup_htmx = await client.post(
        "/admin/backups/create",
        headers=hx_headers,
        follow_redirects=False,
    )
    assert backup_htmx.status_code == 200
    assert "beaker_backup_" in backup_htmx.text


async def test_per_provider_model_discovery_and_saved_model_restoration(client: AsyncClient) -> None:
    # 1. Save Google Gemini with a specific model + secret API key
    save_gemini = await client.post(
        "/api/admin/settings/llm",
        json={
            "provider": "gemini",
            "base_url": "http://localhost:1234/v1",
            "model": "gemini-2.5-pro",
            "api_key": "AIzaSyGeminiSavedSecret",
        },
    )
    assert save_gemini.status_code == 200
    snap1 = save_gemini.json()
    assert snap1["runtime"]["llm.provider"] == "gemini"
    assert snap1["runtime"]["llm.model"] == "gemini-2.5-pro"

    # 2. Switch to OpenAI-Compatible local provider and save a local VLM model
    save_local = await client.post(
        "/api/admin/settings/llm",
        json={
            "provider": "openai_compatible",
            "base_url": "http://localhost:1234/v1",
            "model": "smolvlm2-2.2b-instruct",
            "api_key": "",
        },
    )
    assert save_local.status_code == 200
    snap2 = save_local.json()
    assert snap2["runtime"]["llm.provider"] == "openai_compatible"
    assert snap2["runtime"]["llm.model"] == "smolvlm2-2.2b-instruct"

    # Gemini profile MUST retain its previously saved model & masked secret
    profiles = snap2["llm_profiles"]
    assert profiles["gemini"]["model"] == "gemini-2.5-pro"
    assert profiles["gemini"]["has_saved_model"] is True
    assert profiles["gemini"]["has_secret_key"] is True
    assert profiles["gemini"]["masked_api_key"] == SECRET_MASK
    assert profiles["openai_compatible"]["model"] == "smolvlm2-2.2b-instruct"

    # 3. Switching back to Gemini fetches live Gemini models using stored secret
    #    and re-activates gemini-2.5-pro while listing all selectable models
    seen_gemini_key: dict[str, str | None] = {"key": None}

    async def _fake_gemini_models(api_key: str | None = None, timeout_seconds: float = 4.5) -> list[str]:
        seen_gemini_key["key"] = api_key
        return ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"]

    with patch("app.services.llm_service.LLMService._fetch_gemini_models", side_effect=_fake_gemini_models):
        gem_models_resp = await client.post(
            "/api/admin/llm/models",
            json={"provider": "gemini", "api_key": SECRET_MASK},
        )
    assert gem_models_resp.status_code == 200
    gem_data = gem_models_resp.json()
    assert seen_gemini_key["key"] == "AIzaSyGeminiSavedSecret"
    assert gem_data["source"] == "live"
    assert gem_data["selected_model"] == "gemini-2.5-pro"
    assert "gemini-2.5-flash" in gem_data["models"]
    assert "gemini-2.5-pro" in gem_data["models"]

    # 4. Switching to OpenAI-compatible fetches live /v1/models and re-activates smolvlm2-2.2b-instruct
    async def _fake_openai_models(
        base_url: str,
        api_key: str | None = None,
        timeout_seconds: float = 4.0,
    ) -> list[str]:
        assert base_url == "http://localhost:1234/v1"
        return ["qwen2.5-vl-7b-instruct", "smolvlm2-2.2b-instruct"]

    with patch("app.services.llm_service.LLMService._fetch_openai_models", side_effect=_fake_openai_models):
        local_models_resp = await client.post(
            "/api/admin/llm/models",
            json={"provider": "openai_compatible"},
        )
    assert local_models_resp.status_code == 200
    local_data = local_models_resp.json()
    assert local_data["source"] == "live"
    assert local_data["selected_model"] == "smolvlm2-2.2b-instruct"
    assert "qwen2.5-vl-7b-instruct" in local_data["models"]

    # 5. Unconfigured Anthropic returns fallback list cleanly without error
    ant_models_resp = await client.post(
        "/api/admin/llm/models",
        json={"provider": "anthropic"},
    )
    assert ant_models_resp.status_code == 200
    ant_data = ant_models_resp.json()
    assert ant_data["source"] == "fallback"
    assert "claude-3-5-sonnet-latest" in ant_data["models"]

    # 6. Verify /admin renders selectable #llm-model-select dropdown + llmProviderConfig
    admin_html = (await client.get("/admin")).text
    assert 'id="llm-model-select"' in admin_html
    assert 'x-data="llmProviderConfig()"' in admin_html


def test_strict_gemini_and_openai_schemas_omit_additional_properties() -> None:
    import json
    from app.services.llm_service import _build_gemini_multi_schema, _build_openai_multi_schema

    gem_json = json.dumps(_build_gemini_multi_schema())
    oai_json = json.dumps(_build_openai_multi_schema())
    assert "additionalProperties" not in gem_json
    assert "additional_properties" not in gem_json
    assert "additionalProperties" not in oai_json


async def test_multi_component_photo_grouping_and_batch_creation(client: AsyncClient) -> None:
    png_bytes = _make_png_bytes(1200, 1600)

    # Case A: 4 identical DIP-14 ICs on ESD foam -> grouped into 1 item with detected_quantity == 4 & 4 boxes
    async def _fake_four_identical_dips(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "CD4011BE Quad NAND",
                    "description": "Quad 2-input CMOS NAND gate",
                    "category_path": ["Electronics", "Integrated Circuits (ICs)", "Logic ICs"],
                    "quantity": 1,
                    "ymin": 0.10 + i * 0.20,
                    "xmin": 0.25,
                    "ymax": 0.24 + i * 0.20,
                    "xmax": 0.75,
                    "ocr_text": f"TI CD4011BE 24A{i}",
                    "package": "DIP-14",
                    "manufacturer": "Texas Instruments",
                    "mpn": "CD4011BE",
                    "ic_subgroup": "logic",
                    "confidence": 0.95,
                }
                for i in range(4)
            ]
        }

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_fake_four_identical_dips):
        same_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": ""},
            files={"camera_image": ("4xdip14.png", png_bytes, "image/png")},
        )
    assert same_resp.status_code == 200
    same_html = same_resp.text
    assert 'value="4"' in same_html
    assert "4× counted in photo" in same_html
    assert same_html.count('class="bbox-rect"') == 4

    # Case B: Multiple distinct components in one photo -> renders /items/create-batch & saves all selected
    async def _fake_mixed_components(*_args, **_kwargs):
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "SN74HC00N",
                    "description": "Quad 2-Input NAND Gate",
                    "category_path": ["Electronics", "Integrated Circuits (ICs)", "Logic ICs"],
                    "quantity": 1,
                    "ymin": 0.12,
                    "xmin": 0.20,
                    "ymax": 0.30,
                    "xmax": 0.78,
                    "ocr_text": "SN74HC00N",
                    "package": "DIP-14",
                    "manufacturer": "Texas Instruments",
                    "mpn": "SN74HC00N",
                    "confidence": 0.96,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "SN74HC00N",
                    "description": "Quad 2-Input NAND Gate",
                    "category_path": ["Electronics", "Integrated Circuits (ICs)", "Logic ICs"],
                    "quantity": 1,
                    "ymin": 0.36,
                    "xmin": 0.20,
                    "ymax": 0.54,
                    "xmax": 0.78,
                    "ocr_text": "SN74HC00N",
                    "package": "DIP-14",
                    "manufacturer": "Texas Instruments",
                    "mpn": "SN74HC00N",
                    "confidence": 0.94,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LM358P Dual Op-Amp",
                    "description": "Dual operational amplifier",
                    "category_path": ["Electronics", "Integrated Circuits (ICs)", "Analog ICs"],
                    "quantity": 1,
                    "ymin": 0.62,
                    "xmin": 0.24,
                    "ymax": 0.80,
                    "xmax": 0.74,
                    "ocr_text": "LM358P",
                    "package": "DIP-8",
                    "manufacturer": "Texas Instruments",
                    "mpn": "LM358P",
                    "confidence": 0.92,
                },
            ]
        }

    with patch("app.services.llm_service.LLMService._call_openai_compatible", side_effect=_fake_mixed_components):
        mixed_resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": ""},
            files={"upload_image": ("mixed_ics.png", png_bytes, "image/png")},
        )
    assert mixed_resp.status_code == 200
    mixed_html = mixed_resp.text
    assert 'action="/items/create-batch"' in mixed_html
    assert "2 distinct component types detected" in mixed_html
    assert "SN74HC00N" in mixed_html
    assert "LM358P Dual Op-Amp" in mixed_html

    marker = 'name="staged_image_url" value="'
    st_idx = mixed_html.index(marker) + len(marker)
    staged_batch_url = mixed_html[st_idx : mixed_html.index('"', st_idx)]

    batch_save = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": staged_batch_url,
            "item_count": "2",
            "include__0": "true",
            "name__0": "SN74HC00N",
            "description__0": "Quad 2-Input NAND Gate",
            "category_path_str__0": "Electronics > Integrated Circuits (ICs) > Logic ICs",
            "approve_new_category__0": "true",
            "initial_quantity__0": "2",
            "min_quantity__0": "2",
            "unit__0": "pcs",
            "attr_package__0": "DIP-14",
            "attr_footprint__0": "Package_DIP:DIP-14_W7.62mm",
            "attr_mpn__0": "SN74HC00N",
            "attr_manufacturer__0": "Texas Instruments",
            "ocr_text__0": "SN74HC00N",
            "bbox_json__0": "[0.12, 0.2, 0.3, 0.78]",
            "include__1": "true",
            "name__1": "LM358P Dual Op-Amp",
            "description__1": "Dual operational amplifier",
            "category_path_str__1": "Electronics > Integrated Circuits (ICs) > Analog ICs",
            "approve_new_category__1": "true",
            "initial_quantity__1": "1",
            "min_quantity__1": "2",
            "unit__1": "pcs",
            "attr_package__1": "DIP-8",
            "attr_footprint__1": "Package_DIP:DIP-8-N6_W7.62mm",
            "attr_mpn__1": "LM358P",
            "attr_manufacturer__1": "Texas Instruments",
            "ocr_text__1": "LM358P",
            "bbox_json__1": "[0.62, 0.24, 0.8, 0.74]",
        },
        follow_redirects=False,
    )
    assert batch_save.status_code == 303
    assert batch_save.headers["location"] == "/?batch_created=2"

    dash = await client.get("/?batch_created=2")
    assert dash.status_code == 200
    assert "Stored 2 components" in dash.text
    assert "SN74HC00N" in dash.text
    assert "LM358P Dual Op-Amp" in dash.text

    session_factory = get_session_factory()
    async with session_factory() as session:
        i1 = (await session.execute(select(Item).where(Item.name == "SN74HC00N"))).scalar_one()
        i2 = (await session.execute(select(Item).where(Item.name == "LM358P Dual Op-Amp"))).scalar_one()
        assert i1.image_path is not None and i1.image_path.startswith("/uploads/item_")
        assert i2.image_path == i1.image_path


@pytest.mark.asyncio
async def test_inspector_import_preserves_detected_quantity_without_location(client: AsyncClient) -> None:
    # 1. Single-part Inspector save (/items/create) without selecting a storage location
    single_resp = await client.post(
        "/items/create",
        data={
            "name": "470 kOhm Widerstand",
            "description": "Bedrahteter Kohleschicht-Widerstand, 470 kΩ ±5%",
            "category_path_str": "Electronics > Resistors",
            "approve_new_category": "true",
            "storage_location_id": "",
            "initial_quantity": "8",
            "min_quantity": "2",
            "unit": "pcs",
            "attr_component_class": "resistor",
            "attr_value": "470 kΩ ±5%",
            "attr_package": "Axial",
            "attr_footprint": "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
        },
        follow_redirects=False,
    )
    assert single_resp.status_code == 303
    single_url = single_resp.headers["location"]
    single_id = int(single_url.rsplit("/", 1)[-1])

    # 2. Multi-part Inspector save (/items/create-batch) without selecting storage locations
    batch_resp = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": "",
            "item_count": "2",
            "include__0": "true",
            "name__0": "TL072CP",
            "category_path_str__0": "Electronics > Integrated Circuits (ICs)",
            "approve_new_category__0": "true",
            "storage_location_id__0": "",
            "initial_quantity__0": "4",
            "min_quantity__0": "2",
            "unit__0": "pcs",
            "attr_mpn__0": "TL072CP",
            "include__1": "true",
            "name__1": "LT1013CP",
            "category_path_str__1": "Electronics > Integrated Circuits (ICs)",
            "approve_new_category__1": "true",
            "storage_location_id__1": "",
            "initial_quantity__1": "3",
            "min_quantity__1": "2",
            "unit__1": "pcs",
            "attr_mpn__1": "LT1013CP",
        },
        follow_redirects=False,
    )
    assert batch_resp.status_code == 303

    items_resp = await client.get("/api/items")
    assert items_resp.status_code == 200
    by_name = {it["name"]: it for it in items_resp.json()}

    assert by_name["470 kOhm Widerstand"]["total_quantity"] == 8.0
    assert by_name["470 kOhm Widerstand"]["restock_status"] == "OK"
    assert by_name["470 kOhm Widerstand"]["is_low_stock"] is False

    assert by_name["TL072CP"]["total_quantity"] == 4.0
    assert by_name["TL072CP"]["restock_status"] == "OK"
    assert by_name["LT1013CP"]["total_quantity"] == 3.0
    assert by_name["LT1013CP"]["restock_status"] == "OK"

    # 3. Detail view displays 8 pcs and prefills bin assignment quantity with 8
    bin_resp = await client.post("/api/locations", json={"name": "Sortimentkasten 1"})
    assert bin_resp.status_code == 201
    bin_id = bin_resp.json()["id"]

    detail_resp = await client.get(single_url)
    assert detail_resp.status_code == 200
    assert "8 pcs" in detail_resp.text
    assert 'value="8"' in detail_resp.text

    # 4. Assigning a bin transfers the unassigned stock into the bin without double-counting
    assign_resp = await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(single_id),
            "storage_location_id": str(bin_id),
            "delta": "8",
        },
        follow_redirects=False,
    )
    assert assign_resp.status_code == 303

    items_after = {it["name"]: it for it in (await client.get("/api/items")).json()}
    assert items_after["470 kOhm Widerstand"]["total_quantity"] == 8.0

    # Subsequent +1 adjustment on the assigned bin increments total stock to 9
    await client.post(
        "/stocks/adjust",
        data={
            "item_id": str(single_id),
            "storage_location_id": str(bin_id),
            "delta": "1",
        },
        follow_redirects=False,
    )
    items_final = {it["name"]: it for it in (await client.get("/api/items")).json()}
    assert items_final["470 kOhm Widerstand"]["total_quantity"] == 9.0


@pytest.mark.asyncio
async def test_multi_group_batch_import_shows_all_groups_even_with_many_low_stock_items(
    client: AsyncClient,
) -> None:
    # Seed > 12 existing low-stock items so low-stock entries exceed the 12-row dashboard cap
    for idx in range(14):
        resp = await client.post(
            "/api/items",
            json={
                "name": f"Legacy Low Stock Part {idx}",
                "unit": "pcs",
                "min_quantity": 2,
                "initial_quantity": 0,
            },
        )
        assert resp.status_code == 201

    bin_a = (await client.post("/api/locations", json={"name": "Fach 1"})).json()
    bin_b = (await client.post("/api/locations", json={"name": "Fach 2"})).json()

    # Batch-import 2 component groups: TL072CP (qty=2 <= min=2) and LT1013CP (qty=4 > min=2)
    batch_resp = await client.post(
        "/items/create-batch",
        data={
            "staged_image_url": "",
            "item_count": "2",
            "include__0": "true",
            "name__0": "TL072CP Batch Group",
            "category_path_str__0": "Electronics > Integrated Circuits (ICs)",
            "approve_new_category__0": "true",
            "storage_location_id__0": str(bin_b["id"]),
            "initial_quantity__0": "2",
            "min_quantity__0": "2",
            "unit__0": "pcs",
            "attr_mpn__0": "TL072CP",
            "include__1": "true",
            "name__1": "LT1013CP Batch Group",
            "category_path_str__1": "Electronics > Integrated Circuits (ICs)",
            "approve_new_category__1": "true",
            "storage_location_id__1": str(bin_a["id"]),
            "initial_quantity__1": "4",
            "min_quantity__1": "2",
            "unit__1": "pcs",
            "attr_mpn__1": "LT1013CP",
        },
        follow_redirects=False,
    )
    assert batch_resp.status_code == 303
    assert batch_resp.headers["location"] == "/?batch_created=2"

    all_items = {it["name"]: it for it in (await client.get("/api/items")).json()}
    tl_item = all_items["TL072CP Batch Group"]
    lt_item = all_items["LT1013CP Batch Group"]
    assert tl_item["total_quantity"] == 2.0
    assert lt_item["total_quantity"] == 4.0

    # Landing page /?batch_created=2 must display BOTH newly imported component groups
    dash_resp = await client.get(batch_resp.headers["location"])
    assert dash_resp.status_code == 200
    assert f'id="dash-item-row-{tl_item["id"]}"' in dash_resp.text
    assert f'id="dash-item-row-{lt_item["id"]}"' in dash_resp.text


