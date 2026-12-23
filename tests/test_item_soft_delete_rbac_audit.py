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
    AmsEventQueue,
    AuditLog,
    Item,
    ItemStock,
    PcbAnalysis,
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


@pytest.mark.asyncio
async def test_bulk_trash_restore_and_purge_audit_and_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        uploads_dir = data_dir / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        img1 = uploads_dir / "bulk_1.jpg"
        img2 = uploads_dir / "bulk_2.jpg"
        img1.write_bytes(b"img1")
        img2.write_bytes(b"img2")

        async with factory() as session:
            it1 = await InventoryService.create_item(
                session,
                name="Bulk Cap 100nF",
                plugin_type="electronics",
                image_path="/uploads/bulk_1.jpg",
                user_id=1,
            )
            it2 = await InventoryService.create_item(
                session,
                name="Bulk Res 10k",
                plugin_type="electronics",
                image_path="/uploads/bulk_2.jpg",
                user_id=1,
            )
            it3 = await InventoryService.create_item(
                session,
                name="Bulk BOM IC",
                plugin_type="electronics",
                user_id=1,
            )
            assert it1.id and it2.id and it3.id
            proj = Project(name="Bulk BOM Project", owner_user_id=1)
            session.add(proj)
            await session.flush()
            session.add(ProjectBomItem(project_id=proj.id, item_id=it3.id, required_quantity=1.0))
            await session.commit()

            for iid in (it1.id, it2.id, it3.id):
                await InventoryService.soft_delete_item(session, iid, user_id=1)

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Bulk-restore it1 & it2 via HTMX form POST
            restore_resp = await client.post(
                "/admin/trash/bulk-restore",
                data={"item_ids": [str(it1.id), str(it2.id)], "domain": ""},
                headers={"HX-Request": "true"},
            )
            assert restore_resp.status_code == 200
            assert 'id="admin-trash-bulk-summary"' in restore_resp.text
            assert "2" in restore_resp.text

            async with factory() as session:
                r1 = await session.get(Item, it1.id)
                r2 = await session.get(Item, it2.id)
                assert r1 is not None and r1.deleted_at is None and r1.deleted_by_user_id is None
                assert r2 is not None and r2.deleted_at is None and r2.deleted_by_user_id is None
                restore_logs = (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "restore",
                            AuditLog.entity_id.in_([it1.id, it2.id]),
                        )
                    )
                ).scalars().all()
                assert {log.entity_id for log in restore_logs} == {it1.id, it2.id}

                # Soft-delete it1 & it2 again for bulk-purge test
                await InventoryService.soft_delete_item(session, it1.id, user_id=1)
                await InventoryService.soft_delete_item(session, it2.id, user_id=1)

            # 2. Bulk-purge without force skips BOM-referenced it3, purges it1 & it2 + files
            purge_no_force = await client.post(
                "/admin/trash/bulk-purge",
                json={"item_ids": [it1.id, it2.id, it3.id], "force": False},
            )
            assert purge_no_force.status_code == 200
            pj = purge_no_force.json()
            assert pj["purged_count"] == 2
            assert pj["skipped_count"] == 1
            assert pj["bom_blocked_ids"] == [it3.id]
            assert not img1.exists()
            assert not img2.exists()

            async with factory() as session:
                assert await session.get(Item, it1.id) is None
                assert await session.get(Item, it2.id) is None
                assert await session.get(Item, it3.id) is not None
                hd_logs = (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "hard_delete",
                            AuditLog.entity_id.in_([it1.id, it2.id]),
                        )
                    )
                ).scalars().all()
                assert {log.entity_id for log in hd_logs} == {it1.id, it2.id}
                assert all(log.snapshot_json.get("name") for log in hd_logs)

            # 3. Bulk-purge with force=True removes BOM-referenced it3 as well
            purge_force = await client.post(
                "/admin/trash/bulk-purge",
                data={"empty_trash": "true", "force": "true"},
                headers={"HX-Request": "true"},
            )
            assert purge_force.status_code == 200
            async with factory() as session:
                assert await session.get(Item, it3.id) is None
                hd3 = (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "hard_delete",
                            AuditLog.entity_id == it3.id,
                        )
                    )
                ).scalar_one()
                assert hd3.snapshot_json["name"] == "Bulk BOM IC"
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bulk_trash_rbac_and_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="local")
    try:
        async with factory() as session:
            roles = {r.name: r for r in (await session.execute(select(Role))).scalars().all()}
            elec_maint_role = Role(
                name="elec_maint_bulk",
                description="Electronics-only maintainer",
                permissions=list(roles["maintainer"].permissions),
                allowed_plugin_types=["electronics"],
            )
            session.add(elec_maint_role)
            await session.flush()

            await AuthService.create_user(
                session, username="member_b", display_name="Member B", role_id=roles["member"].id, password="password123"
            )
            await AuthService.create_user(
                session, username="maint_b", display_name="Maint B", role_id=elec_maint_role.id, password="password123"
            )
            await AuthService.create_user(
                session, username="admin_b", display_name="Admin B", role_id=roles["admin"].id, password="password123"
            )

            e_item = await InventoryService.create_item(
                session, name="Elec Bulk Item", plugin_type="electronics", user_id=1
            )
            f_item = await InventoryService.create_item(
                session, name="Filament Bulk Item", plugin_type="filament", user_id=1
            )
            assert e_item.id and f_item.id
            await InventoryService.soft_delete_item(session, e_item.id, user_id=1)
            await InventoryService.soft_delete_item(session, f_item.id, user_id=1)
            await session.commit()

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. Guest -> 403 Forbidden
            assert (await client.post("/admin/trash/bulk-restore", json={"item_ids": [e_item.id]})).status_code == 403
            assert (await client.post("/admin/trash/bulk-purge", json={"item_ids": [e_item.id]})).status_code == 403

            # 2. Member -> 403 Forbidden
            await client.post("/login", data={"username": "member_b", "password": "password123"}, follow_redirects=False)
            assert (await client.post("/admin/trash/bulk-restore", json={"item_ids": [e_item.id]})).status_code == 403
            assert (await client.post("/admin/trash/bulk-purge", json={"item_ids": [e_item.id]})).status_code == 403

            # 3. Electronics-only maintainer -> 403 on bulk-purge, 200 on bulk-restore (skips filament, restores electronics)
            await client.post("/login", data={"username": "maint_b", "password": "password123"}, follow_redirects=False)
            trash_maint = await client.get("/admin?tab=trash")
            assert trash_maint.status_code == 200
            assert 'id="admin-trash-select-all"' in trash_maint.text
            assert 'id="admin-trash-bulk-restore-btn"' in trash_maint.text
            assert 'id="admin-trash-bulk-purge-btn"' not in trash_maint.text
            assert 'id="admin-trash-empty-btn"' not in trash_maint.text

            assert (await client.post("/admin/trash/bulk-purge", json={"item_ids": [e_item.id]})).status_code == 403
            rest_maint = await client.post(
                "/admin/trash/bulk-restore",
                json={"item_ids": [e_item.id, f_item.id]},
            )
            assert rest_maint.status_code == 200
            rj = rest_maint.json()
            assert rj["restored_count"] == 1
            assert rj["skipped_count"] == 1
            assert rj["restored_ids"] == [e_item.id]
            assert rj["skipped_ids"] == [f_item.id]

            # 4. Admin -> sees bulk-purge & empty-trash buttons and can purge
            await client.post("/login", data={"username": "admin_b", "password": "password123"}, follow_redirects=False)
            trash_admin = await client.get("/admin?tab=trash")
            assert trash_admin.status_code == 200
            assert 'id="admin-trash-bulk-purge-btn"' in trash_admin.text
            assert 'id="admin-trash-empty-btn"' in trash_admin.text
    finally:
        await dispose_engine()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_bulk_purge_unlinks_ams_event_and_pcb_analysis_fk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, factory = await _setup_env(tmp_path, monkeypatch, auth_mode="disabled")
    try:
        async with factory() as session:
            fil = await InventoryService.create_item(
                session, name="Bambu PLA Jade White", plugin_type="filament", user_id=1
            )
            elec = await InventoryService.create_item(
                session, name="PCB Board Rev1", plugin_type="electronics", user_id=1
            )
            assert fil.id and elec.id
            ams_ev = AmsEventQueue(
                printer_id="p1s-01",
                slot_index=0,
                matched_item_id=fil.id,
            )
            pcb = PcbAnalysis(
                title="Test PCB",
                owner_user_id=1,
                item_id=elec.id,
            )
            session.add(ams_ev)
            session.add(pcb)
            await session.commit()
            assert ams_ev.id and pcb.id

            await InventoryService.soft_delete_item(session, fil.id, user_id=1)
            await InventoryService.soft_delete_item(session, elec.id, user_id=1)

            res = await InventoryService.bulk_purge_items(session, [fil.id, elec.id], user_id=1)
            assert res["purged_count"] == 2
            assert res["skipped_count"] == 0

            await session.refresh(ams_ev)
            await session.refresh(pcb)
            assert ams_ev.matched_item_id is None
            assert pcb.item_id is None
    finally:
        await dispose_engine()
        get_settings.cache_clear()
