"""Tests for RBAC-controlled Item soft-delete, trash, hard-delete, and AuditLog across domains."""

from __future__ import annotations

from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import (
    AuditLog,
    Item,
    ItemStock,
    Project,
    ProjectBomItem,
    Role,
    TransactionReason,
)
from app.services import AuthService, InventoryService, RestockService


async def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auth_mode: str = "required"):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'test_soft_delete.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("AUTH_ALLOW_GUEST", "true")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_defaults(session)
        await session.commit()
    return data_dir, factory


@pytest.mark.asyncio
async def test_soft_delete_restore_and_purge_across_domains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        uploads_dir = data_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        img_file = uploads_dir / "item_purge_test.jpg"
        crop_file = uploads_dir / "crop_purge_test.jpg"
        img_file.write_bytes(b"fake-jpeg")
        crop_file.write_bytes(b"fake-crop")

        async with factory() as session:
            loc = await InventoryService.create_location(session, name="Trash Test Bin")
            assert loc.id is not None

            created_ids: dict[str, int] = {}
            for domain in ("electronics", "fasteners", "filament", "literature"):
                item = await InventoryService.create_item(
                    session,
                    name=f"Test {domain} part",
                    plugin_type=domain,
                    min_quantity=5.0,
                    user_id=1,
                    image_path="/uploads/item_purge_test.jpg" if domain == "electronics" else None,
                    crop_image_path="/uploads/crop_purge_test.jpg" if domain == "electronics" else None,
                )
                assert item.id is not None
                created_ids[domain] = item.id
                await InventoryService.adjust_stock(
                    session,
                    item_id=item.id,
                    storage_location_id=loc.id,
                    user_id=1,
                    delta=2.0,
                    reason=TransactionReason.RESTOCK,
                )

            proj = Project(name="BOM Warning Project", owner_user_id=1)
            session.add(proj)
            await session.flush()
            session.add(
                ProjectBomItem(
                    project_id=proj.id,
                    item_id=created_ids["electronics"],
                    required_qty=3.0,
                )
            )
            await session.commit()

            # Check delete impact helper
            impact = await InventoryService.get_item_delete_impact(session, created_ids["electronics"])
            assert impact["total_stock"] == 2.0
            assert impact["bom_count"] == 1

            # Soft-delete all 4 domain items
            for domain, iid in created_ids.items():
                res = await InventoryService.soft_delete_item(
                    session, iid, user_id=1, reason=f"cleanup {domain}"
                )
                assert res["soft_deleted"] is True

                # Hidden from search, summary, location contents, restock
                assert await InventoryService.get_item_summary(session, iid) is None
                assert all(s.item.id != iid for s in await InventoryService.search_items(session, plugin_type=domain))
                assert all(r.item.id != iid for r in await InventoryService.get_location_stocks(session, loc.id))
                assert all(e.summary.item.id != iid for e in await RestockService.list_restock_items(session))

            # Verify AuditLog soft_delete entries
            logs = await InventoryService.list_audit_logs(session, action="soft_delete")
            assert len(logs) == 4

            # Restore filament item and verify it reappears
            restored = await InventoryService.restore_item(
                session, created_ids["filament"], user_id=1, reason="needed again"
            )
            assert restored.deleted_at is None
            assert await InventoryService.get_item_summary(session, created_ids["filament"]) is not None
            assert any(
                s.item.id == created_ids["filament"]
                for s in await InventoryService.search_items(session, plugin_type="filament")
            )

            # Purge electronics item -> removes DB record + files, leaves AuditLog
            purge_res = await InventoryService.purge_item(
                session, created_ids["electronics"], user_id=1, reason="permanent removal"
            )
            assert purge_res["purged_id"] == created_ids["electronics"]
            assert not img_file.exists()
            assert not crop_file.exists()
            assert await session.get(Item, created_ids["electronics"]) is None
            assert (
                await session.execute(
                    select(ItemStock).where(ItemStock.item_id == created_ids["electronics"])
                )
            ).first() is None
            assert (
                await session.execute(
                    select(ProjectBomItem).where(ProjectBomItem.item_id == created_ids["electronics"])
                )
            ).first() is None

            hard_logs = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.entity_id == created_ids["electronics"],
                        AuditLog.action == "hard_delete",
                    )
                )
            ).scalars().all()
            assert len(hard_logs) == 1
            assert hard_logs[0].snapshot_json.get("name") == "Test electronics part"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_soft_delete_restore_purge_rbac_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="local")
    try:
        async with factory() as session:
            roles = {
                r.name: r
                for r in (await session.execute(select(Role))).scalars().all()
            }
            elec_maintainer_role = Role(
                name="elec_maintainer",
                description="Electronics-only maintainer",
                permissions=list(roles["maintainer"].permissions),
                allowed_plugin_types=["electronics"],
            )
            session.add(elec_maintainer_role)
            await session.flush()

            await AuthService.create_user(
                session, username="member1", display_name="Member", role_id=roles["member"].id, password="password123"
            )
            await AuthService.create_user(
                session, username="maint1", display_name="Maintainer", role_id=roles["maintainer"].id, password="password123"
            )
            await AuthService.create_user(
                session, username="elecmaint", display_name="Elec Maint", role_id=elec_maintainer_role.id, password="password123"
            )
            await AuthService.create_user(
                session, username="admin1", display_name="Admin", role_id=roles["admin"].id, password="password123"
            )

            elec_item = await InventoryService.create_item(
                session, name="RBAC Resistor", plugin_type="electronics", user_id=1
            )
            fil_item = await InventoryService.create_item(
                session, name="RBAC PLA Spool", plugin_type="filament", user_id=1
            )
            assert elec_item.id is not None and fil_item.id is not None
            await session.commit()

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Guest -> 403 Forbidden
            assert (await client.delete(f"/api/items/{elec_item.id}")).status_code == 403
            assert (await client.post(f"/api/items/{elec_item.id}/restore")).status_code == 403
            assert (await client.delete(f"/api/items/{elec_item.id}/purge")).status_code == 403

            # 2. Member -> 403 Forbidden and no Delete button in UI
            login_m = await client.post("/login", data={"username": "member1", "password": "password123"}, follow_redirects=False)
            assert login_m.status_code in (302, 303)
            assert (await client.delete(f"/api/items/{elec_item.id}")).status_code == 403
            assert (await client.post(f"/items/{elec_item.id}/delete")).status_code == 403
            assert (await client.get("/api/admin/trash")).status_code == 403
            detail_m = await client.get(f"/items/{elec_item.id}")
            assert 'id="detail-item-delete-btn"' not in detail_m.text

            # 3. Electronics-only maintainer -> 403 on filament, 200 on electronics soft-delete & restore, 403 on purge
            await client.post("/login", data={"username": "elecmaint", "password": "password123"}, follow_redirects=False)
            assert (await client.delete(f"/api/items/{fil_item.id}")).status_code == 403
            assert (await client.delete(f"/api/items/{elec_item.id}")).status_code == 200
            assert (await client.delete(f"/api/items/{elec_item.id}/purge")).status_code == 403
            assert (await client.post(f"/api/items/{elec_item.id}/restore")).status_code == 200

            # 4. Admin -> soft-delete, view /admin?tab=trash, purge
            await client.post("/login", data={"username": "admin1", "password": "password123"}, follow_redirects=False)
            detail_a = await client.get(f"/items/{elec_item.id}")
            assert 'id="detail-item-delete-btn"' in detail_a.text
            assert (await client.delete(f"/api/items/{elec_item.id}")).status_code == 200
            trash_page = await client.get("/admin?tab=trash")
            assert trash_page.status_code == 200
            assert "Papierkorb" in trash_page.text or "Trash" in trash_page.text
            assert "RBAC Resistor" in trash_page.text

            purge_resp = await client.delete(f"/api/items/{elec_item.id}/purge")
            assert purge_resp.status_code == 200
            assert purge_resp.json()["purged_id"] == elec_item.id
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_soft_delete_redirects_to_item_domain_and_respects_safe_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        domains = ("filament", "literature", "fasteners", "electronics")
        standard_ids: dict[str, int] = {}
        htmx_ids: dict[str, int] = {}
        async with factory() as session:
            for dom in domains:
                it_std = await InventoryService.create_item(
                    session, name=f"Std {dom}", plugin_type=dom, user_id=1
                )
                it_htmx = await InventoryService.create_item(
                    session, name=f"Htmx {dom}", plugin_type=dom, user_id=1
                )
                assert it_std.id is not None and it_htmx.id is not None
                standard_ids[dom] = it_std.id
                htmx_ids[dom] = it_htmx.id

            safe_next_item = await InventoryService.create_item(
                session, name="Safe Next Spool", plugin_type="filament", user_id=1
            )
            unsafe_next_item = await InventoryService.create_item(
                session, name="Unsafe Next Book", plugin_type="literature", user_id=1
            )
            assert safe_next_item.id is not None and unsafe_next_item.id is not None
            await session.commit()

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            for dom in domains:
                expected_url = f"/items?plugin_type={dom}"

                # Standard form POST -> 303 to own domain
                std_resp = await client.post(
                    f"/items/{standard_ids[dom]}/delete", follow_redirects=False
                )
                assert std_resp.status_code == 303
                assert std_resp.headers["location"] == expected_url

                # Following the redirect renders the matching domain view
                list_resp = await client.get(expected_url)
                assert list_resp.status_code == 200
                assert f'href="/inventory?domain={dom}" role="tab"\n    aria-selected="true"' in list_resp.text

                # HTMX form POST -> 200 with HX-Redirect to own domain
                htmx_resp = await client.post(
                    f"/items/{htmx_ids[dom]}/delete",
                    headers={"HX-Request": "true"},
                    follow_redirects=False,
                )
                assert htmx_resp.status_code == 200
                assert htmx_resp.headers["HX-Redirect"] == expected_url

            # Valid internal return_to/next is honored
            safe_resp = await client.post(
                f"/items/{safe_next_item.id}/delete",
                data={"return_to": "/locations/7"},
                follow_redirects=False,
            )
            assert safe_resp.status_code == 303
            assert safe_resp.headers["location"] == "/locations/7"

            # Open-redirect attempts fall back to item's own domain
            unsafe_resp = await client.post(
                f"/items/{unsafe_next_item.id}/delete?next=https://evil.example/phish",
                headers={"HX-Request": "true"},
                follow_redirects=False,
            )
            assert unsafe_resp.status_code == 200
            assert unsafe_resp.headers["HX-Redirect"] == "/items?plugin_type=literature"
    finally:
        await dispose_engine()
        get_settings.cache_clear()
