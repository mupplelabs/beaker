"""Tests for Project Tasks (Todo list, Kanban board, BOM linking, Dashboard widget)."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import Item, ProjectTask, ProjectTaskStatus
from app.services import ProjectService


@pytest.fixture()
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_url = f"sqlite+aiosqlite:///{data_dir / 'beaker_project_tasks.db'}"
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "disabled")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()
    await dispose_engine()
    await configure_engine(db_url)
    await init_db()
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Trigger auth bootstrap so default admin user (id=1) exists.
        await client.get("/")
        yield client, get_session_factory()
    await dispose_engine()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_project_tasks_crud_kanban_bom_link_and_dashboard_widget(env):
    client, session_factory = env

    async with session_factory() as session:
        item = Item(
            code="BKR-RES-10K",
            name="10k Resistor 0805",
            plugin_type="electronics",
            unit="pcs",
            min_quantity=10,
        )
        session.add(item)
        await session.commit()
        await session.refresh(item)
        proj = await ProjectService.create_project(
            session,
            name="USB-C Power Board",
            description="Test project",
            owner_user_id=1,
        )
        bom = await ProjectService.add_bom_item(
            session,
            int(proj.id),
            item_id=int(item.id),
            required_quantity=4,
        )
        project_id = int(proj.id)
        bom_id = int(bom.id)

    # 1. Create task via HTMX linked to BOM item
    resp = await client.post(
        f"/projects/{project_id}/tasks",
        data={
            "title": "Order 10k resistors",
            "priority": "high",
            "milestone": "Rev A",
            "due_date": "2026-12-31",
            "bom_item_id": str(bom_id),
            "view_mode": "kanban",
        },
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    assert "Order 10k resistors" in resp.text
    assert "Rev A" in resp.text
    assert "BKR-RES-10K" in resp.text
    assert 'data-kanban-col="todo"' in resp.text

    async with session_factory() as session:
        tasks = await ProjectService.list_tasks(session, project_id)
        assert len(tasks) == 1
        task_id = int(tasks[0].id)
        assert tasks[0].bom_item_id == bom_id
        assert tasks[0].status == ProjectTaskStatus.TODO

    # 2. Dashboard home should display the open task in the project_tasks widget
    dash_resp = await client.get("/")
    assert dash_resp.status_code == 200
    assert "Order 10k resistors" in dash_resp.text
    assert f"/projects/{project_id}?tab=tasks" in dash_resp.text

    # 3. Move task to in_progress, then done via toggle
    toggle_ip = await client.post(
        f"/projects/{project_id}/tasks/{task_id}/toggle",
        data={"target_status": "in_progress", "view_mode": "kanban"},
        headers={"HX-Request": "true"},
    )
    assert toggle_ip.status_code == 200

    toggle_done = await client.post(
        f"/projects/{project_id}/tasks/{task_id}/toggle",
        data={"target_status": "done", "view_mode": "list"},
        headers={"HX-Request": "true"},
    )
    assert toggle_done.status_code == 200
    assert "1/1" in toggle_done.text

    async with session_factory() as session:
        done_task = await session.get(ProjectTask, task_id)
        assert done_task is not None
        assert done_task.status == ProjectTaskStatus.DONE
        assert done_task.completed_at is not None

    # 4. Update task title & clear milestone
    upd = await client.post(
        f"/projects/{project_id}/tasks/{task_id}/update",
        data={
            "title": "Solder 10k resistors",
            "status": "todo",
            "priority": "medium",
            "milestone": "Rev B",
            "bom_item_id": str(bom_id),
            "view_mode": "list",
        },
        headers={"HX-Request": "true"},
    )
    assert upd.status_code == 200
    assert "Solder 10k resistors" in upd.text
    assert "Rev B" in upd.text

    # 5. Project detail page includes Tasks tab & BOM link badge
    detail = await client.get(f"/projects/{project_id}?tab=tasks")
    assert detail.status_code == 200
    assert "project-panel-tasks" in detail.text
    assert "Solder 10k resistors" in detail.text

    # 6. Delete task
    del_resp = await client.post(
        f"/projects/{project_id}/tasks/{task_id}/delete",
        data={"view_mode": "list"},
        headers={"HX-Request": "true"},
    )
    assert del_resp.status_code == 200
    assert "0/0" in del_resp.text


@pytest.mark.asyncio
async def test_project_delete_cleans_up_tasks(env):
    client, session_factory = env

    async with session_factory() as session:
        proj = await ProjectService.create_project(
            session,
            name="Temp Project",
            description="",
            owner_user_id=1,
        )
        task = await ProjectService.create_task(
            session,
            int(proj.id),
            title="Cleanup check",
        )
        proj_id = int(proj.id)
        task_id = int(task.id)

    async with session_factory() as session:
        await ProjectService.delete_project(session, proj_id)

    async with session_factory() as session:
        assert await session.get(ProjectTask, task_id) is None


@pytest.mark.asyncio
async def test_project_task_notifications_and_overdue_badge(env, monkeypatch: pytest.MonkeyPatch):
    from datetime import datetime, timedelta, timezone
    from app.services.notifications import NotificationService
    from app.services.settings_service import SettingsService

    client, session_factory = env
    scheduled_events: list[tuple[str, str, dict]] = []

    def _fake_schedule_event(event_type, title, message, **kwargs):
        scheduled_events.append((event_type, title, kwargs.get("payload") or {}))
        return None

    monkeypatch.setattr(NotificationService, "schedule_event", _fake_schedule_event)

    async with session_factory() as session:
        await SettingsService.save_notification_settings(
            session,
            on_project_task_created=True,
            on_project_task_overdue=True,
        )
        proj = await ProjectService.create_project(
            session,
            name="Notif Project",
            description="",
            owner_user_id=1,
        )
        past_due = datetime.now(timezone.utc) - timedelta(days=2)
        task = await ProjectService.create_task(
            session,
            int(proj.id),
            title="Solder power stage",
            due_date=past_due,
        )
        proj_id = int(proj.id)
        task_id = int(task.id)

    assert any(ev[0] == "project_task_created" and ev[2].get("task_id") == task_id for ev in scheduled_events)

    # Trigger overdue check: should notify once and set overdue_notified_at
    async with session_factory() as session:
        first_count = await ProjectService.notify_overdue_tasks(session)
        second_count = await ProjectService.notify_overdue_tasks(session)

    assert first_count == 1
    assert second_count == 0
    assert any(ev[0] == "project_task_overdue" and ev[2].get("task_id") == task_id for ev in scheduled_events)

    # UI panel should show Overdue badge for the past-due open task
    panel_resp = await client.get(f"/projects/{proj_id}/tasks/panel")
    assert panel_resp.status_code == 200
    assert "Overdue" in panel_resp.text
