from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AiJobService, AuthService, ImageService, InventoryService


def _make_png_bytes(width: int, height: int) -> bytes:
    img = Image.new("RGB", (width, height), (32, 44, 62))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_issue21_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await AiJobService.clear_all_jobs()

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

    await AiJobService.clear_all_jobs()
    await dispose_engine()
    get_settings.cache_clear()


async def test_issue21_high_res_staging_zoom_to_box_and_macro_crop(client: AsyncClient) -> None:
    # 1. Verify 4000x3000 source photo sends 1600x1200 to LLM while saving 3200x2400 local preview
    sent_to_llm: dict[str, bytes | None] = {"bytes": None}

    async def _fake_grouped_ics(*_args, **kwargs):
        sent_to_llm["bytes"] = kwargs.get("image_bytes")
        return {
            "components": [
                {
                    "component_class": "ic",
                    "suggested_name": "TL072CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.18,
                    "xmin": 0.15,
                    "ymax": 0.34,
                    "xmax": 0.35,
                    "ocr_text": "TL072CP",
                    "mpn": "TL072CP",
                    "package": "DIP-8",
                    "confidence": 0.95,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LT1013CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.40,
                    "xmin": 0.15,
                    "ymax": 0.56,
                    "xmax": 0.37,
                    "ocr_text": "LT1013CP",
                    "mpn": "LT1013CP",
                    "package": "DIP-8",
                    "confidence": 0.94,
                },
                {
                    "component_class": "ic",
                    "suggested_name": "LT1013CP",
                    "category_path": ["Electronics", "Integrated Circuits"],
                    "quantity": 1,
                    "ymin": 0.53,
                    "xmin": 0.64,
                    "ymax": 0.68,
                    "xmax": 0.88,
                    "ocr_text": "LT1013CP",
                    "mpn": "LT1013CP",
                    "package": "DIP-8",
                    "confidence": 0.93,
                },
            ]
        }

    hi_res_png = _make_png_bytes(4000, 3000)
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_grouped_ics,
    ):
        resp = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("esd_foam_ics.png", hi_res_png, "image/png")},
            headers={"HX-Request": "true"},
        )

    assert resp.status_code == 200
    html = resp.text

    # LLM received max-1600px payload
    llm_bytes = sent_to_llm["bytes"]
    assert isinstance(llm_bytes, bytes)
    with Image.open(io.BytesIO(llm_bytes)) as llm_img:
        assert llm_img.size == (1600, 1200)

    # Staged local preview file retained 3200x2400 high-resolution markings
    marker = 'name="staged_image_url" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    staged_url = html[start:end]
    staged_path = ImageService.resolve_upload_url(staged_url)
    assert staged_path is not None and staged_path.is_file()
    with Image.open(staged_path) as staged_img:
        assert staged_img.size == (3200, 2400)

    # 2. Verify Interactive Stage Zoom & Pan controls in bbox_photo_stage.html
    assert 'class="photo-bbox-viewport"' in html
    assert '@wheel.prevent="onWheelZoom($event)"' in html
    assert '@dblclick.stop.prevent="toggleZoomBox(0)"' in html
    assert 'class="bbox-zoom-toolbar"' in html
    assert "zoomToActiveBox(" in html
    assert "cycleGroupBoxZoom(" in html
    assert "Zoom Box" in html

    # 3. Verify Rotatable & High-Contrast <canvas> Macro-Crop strip above Name/MPN
    assert 'class="macro-crop-card"' in html
    assert 'x-ref="macroCanvas"' in html
    assert 'rotateMacroCrop()' in html
    assert 'toggleMacroContrast()' in html
    assert 'stepMacroBox(-1)' in html
    assert 'stepMacroBox(1)' in html
    assert "Marking Inspector (Box Crop)" in html

    # 4. Verify German locale strings
    client.cookies.set("beaker_locale", "de")
    with patch(
        "app.services.llm_service.LLMService._call_openai_compatible",
        side_effect=_fake_grouped_ics,
    ):
        resp_de = await client.post(
            "/items/capture/analyze",
            data={"prompt_text": "", "storage_location_id": ""},
            files={"upload_image": ("esd_foam_ics.png", hi_res_png, "image/png")},
            headers={"HX-Request": "true"},
        )
    assert resp_de.status_code == 200
    assert "Box-Zoom" in resp_de.text
    assert "Beschriftungs-Lupe (Box-Ausschnitt)" in resp_de.text
