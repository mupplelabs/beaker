"""Targeted tests for unified inline confirm banners and beakerConfirm 3rd-button fix."""

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.services import AuthService


def test_beaker_confirm_alt_button_hidden_in_css_and_js():
    css = Path("app/static/css/beaker.css").read_text(encoding="utf-8")
    js = Path("app/static/js/beaker_confirm.js").read_text(encoding="utf-8")

    assert ".beaker-confirm-actions .btn[hidden]" in css
    assert "display: none;" in css
    assert 'altBtn.style.display = "none"' in js
    assert ".beaker-confirm-inline" in css
    assert ".beaker-confirm-inline--compact" in css


@pytest.mark.asyncio
async def test_ask_beaker_and_wiki_and_project_use_inline_confirm_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    drawer_html = Path("app/templates/partials/ask_beaker_drawer.html").read_text(encoding="utf-8")
    panel_html = Path("app/templates/partials/ask_beaker_panel.html").read_text(encoding="utf-8")
    wiki_html = Path("app/templates/wiki/reader.html").read_text(encoding="utf-8")

    assert "clearConfirmOpen = !clearConfirmOpen" in drawer_html
    assert 'data-testid="assistant-clear-confirm-banner"' in panel_html
    assert "beaker-confirm-inline" in panel_html
    assert "clearChat(false)" in panel_html
    assert "beaker-confirm-inline" in wiki_html

    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'beaker_confirm_test.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        create_resp = await client.post(
            "/projects/create",
            data={"name": "Inline Confirm Test Project", "description": "Test"},
            follow_redirects=False,
        )
        assert create_resp.status_code in (302, 303)
        project_url = create_resp.headers["location"]
        assert project_url.startswith("/projects/")

        detail_resp = await client.get(project_url)
        assert detail_resp.status_code == 200
        body = detail_resp.text
        assert 'data-testid="project-delete-confirm-banner"' in body
        assert "beaker-confirm-inline" in body
        assert 'id="project-delete-confirm-btn"' in body
        assert "projects.delete_confirm" not in body

    await dispose_engine()
    get_settings.cache_clear()
