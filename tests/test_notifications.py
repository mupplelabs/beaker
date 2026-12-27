"""Tests for NotificationService, /admin?tab=notifications secret masking, event filtering, and Ask Beaker."""

from __future__ import annotations

import smtplib
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import configure_engine, dispose_engine, get_session_factory, init_db
from app.main import create_app
from app.models import User
from app.services import AssistantService, AuthService, SettingsService
from app.services.notifications import NotificationService
from app.services.settings_service import SECRET_MASK, EffectiveNotificationConfig


async def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    db_path = data_dir / "beaker_test.db"
    db_url = f"sqlite+aiosqlite:///{db_path}"

    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTH_MODE", "local")
    monkeypatch.setenv("SECRET_KEY", "notifications-test-secret")
    monkeypatch.setenv("ADMIN_INITIAL_USER", "admin")
    monkeypatch.setenv("ADMIN_INITIAL_PASSWORD", "adminpass123")
    monkeypatch.setenv("PARTLENS_ENABLED", "false")
    monkeypatch.setenv("DEFAULT_LOCALE", "en")
    get_settings.cache_clear()

    await configure_engine(db_url)
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        await AuthService.bootstrap_startup(session)
        admin = (
            await session.execute(select(User).where(User.username == "admin"))
        ).scalar_one()
    app = create_app()
    return app, factory, admin


async def _login_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/login",
        data={"username": "admin", "password": "adminpass123", "next": "/admin"},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)


def _sample_cfg(**overrides: Any) -> EffectiveNotificationConfig:
    defaults: dict[str, Any] = {
        "webhook_enabled": True,
        "webhook_url": "https://ntfy.example.com/beaker",
        "webhook_method": "POST",
        "webhook_headers_json": '{"Authorization": "Bearer secret-tok"}',
        "has_webhook_headers": True,
        "masked_webhook_headers": SECRET_MASK,
        "smtp_enabled": True,
        "smtp_host": "smtp.example.com",
        "smtp_port": 587,
        "smtp_security": "starttls",
        "smtp_user": "mailer",
        "smtp_password": "smtp-secret-pw",
        "has_smtp_password": True,
        "masked_smtp_password": SECRET_MASK,
        "smtp_from": "beaker@example.com",
        "on_low_stock": False,
        "on_overdue_lending": False,
        "on_ams_unknown_spool": False,
    }
    defaults.update(overrides)
    return EffectiveNotificationConfig(**defaults)


@pytest.mark.asyncio
async def test_admin_notifications_secret_masking_and_preserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, factory, _ = await _setup_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            await _login_admin(client)

            # Save initial secrets
            save_resp = await client.post(
                "/admin/settings/notifications",
                data={
                    "webhook_enabled": "true",
                    "webhook_url": "https://ntfy.example.com/beaker",
                    "webhook_method": "POST",
                    "webhook_headers_json": '{"Authorization": "Bearer supersecret"}',
                    "smtp_enabled": "true",
                    "smtp_host": "smtp.example.com",
                    "smtp_port": "587",
                    "smtp_security": "starttls",
                    "smtp_user": "mailer",
                    "smtp_password": "my-smtp-password",
                    "smtp_from": "beaker@example.com",
                    "on_low_stock": "true",
                },
                headers={"HX-Request": "true"},
            )
            assert save_resp.status_code == 200
            assert "supersecret" not in save_resp.text
            assert "my-smtp-password" not in save_resp.text
            assert SECRET_MASK in save_resp.text

            # /admin?tab=notifications never leaks raw secrets
            tab_resp = await client.get("/admin?tab=notifications")
            assert tab_resp.status_code == 200
            assert "supersecret" not in tab_resp.text
            assert "my-smtp-password" not in tab_resp.text

            # Submitting SECRET_MASK keeps existing secrets intact
            resave_resp = await client.post(
                "/admin/settings/notifications",
                data={
                    "webhook_enabled": "true",
                    "webhook_url": "https://ntfy.example.com/beaker-v2",
                    "webhook_method": "GET",
                    "webhook_headers_json": SECRET_MASK,
                    "smtp_enabled": "true",
                    "smtp_host": "smtp.example.com",
                    "smtp_port": "465",
                    "smtp_security": "ssl",
                    "smtp_user": "mailer",
                    "smtp_password": SECRET_MASK,
                    "smtp_from": "beaker@example.com",
                },
                headers={"HX-Request": "true"},
            )
            assert resave_resp.status_code == 200

            async with factory() as session:
                eff = await SettingsService.get_effective_notification_config(session)
                assert eff.webhook_url == "https://ntfy.example.com/beaker-v2"
                assert eff.webhook_method == "GET"
                assert eff.webhook_headers_json == '{"Authorization": "Bearer supersecret"}'
                assert eff.smtp_password == "my-smtp-password"
                assert eff.smtp_port == 465
                assert eff.smtp_security == "ssl"
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_send_webhook_success_and_timeout_resilience(monkeypatch: pytest.MonkeyPatch):
    captured: list[dict[str, Any]] = []

    class _FakeResponse:
        def __init__(self, status_code: int, text: str = "ok") -> None:
            self.status_code = status_code
            self.text = text

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, json: Any = None, headers: Any = None) -> _FakeResponse:
            captured.append({"method": "POST", "url": url, "json": json, "headers": headers})
            return _FakeResponse(200)

        async def get(self, url: str, params: Any = None, headers: Any = None) -> _FakeResponse:
            captured.append({"method": "GET", "url": url, "params": params, "headers": headers})
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    cfg_post = _sample_cfg(webhook_method="POST")
    ok, detail = await NotificationService.send_webhook(
        "Low Stock", "100uF cap is low", payload={"item_id": 42}, cfg=cfg_post
    )
    assert ok is True
    assert "200" in detail
    assert captured[0]["method"] == "POST"
    assert captured[0]["headers"] == {"Authorization": "Bearer secret-tok"}
    assert captured[0]["json"]["title"] == "Low Stock"

    # Timeout resilience: returns (False, msg) without raising
    cfg_get = _sample_cfg(webhook_method="GET")
    ok_err, detail_err = await NotificationService.send_webhook("Test", "Body", cfg=cfg_get)
    assert ok_err is False
    assert "timed out" in detail_err


@pytest.mark.asyncio
async def test_send_email_success_and_smtp_error_resilience(monkeypatch: pytest.MonkeyPatch):
    sent_messages: list[Any] = []

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: int = 10, **kwargs: Any) -> None:
            self.host = host
            self.port = port
            self.started_tls = False
            self.logged_in: tuple[str, str] | None = None

        def __enter__(self) -> "_FakeSMTP":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def ehlo(self) -> None:
            pass

        def starttls(self, context: Any = None) -> None:
            self.started_tls = True

        def login(self, user: str, pw: str) -> None:
            self.logged_in = (user, pw)

        def send_message(self, msg: Any) -> None:
            sent_messages.append((self.started_tls, self.logged_in, msg))

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

    cfg = _sample_cfg(smtp_security="starttls")
    ok, detail = await NotificationService.send_email(
        "user@example.com", "Subject", "Hello World", cfg=cfg
    )
    assert ok is True
    assert "user@example.com" in detail
    assert len(sent_messages) == 1
    assert sent_messages[0][0] is True
    assert sent_messages[0][1] == ("mailer", "smtp-secret-pw")
    assert sent_messages[0][2]["To"] == "user@example.com"

    # Error resilience
    class _FailingSMTP(_FakeSMTP):
        def send_message(self, msg: Any) -> None:
            raise smtplib.SMTPException("relay denied")

    monkeypatch.setattr(smtplib, "SMTP", _FailingSMTP)
    ok_fail, detail_fail = await NotificationService.send_email(
        "user@example.com", "Subject", "Hello World", cfg=cfg
    )
    assert ok_fail is False
    assert "relay denied" in detail_fail


@pytest.mark.asyncio
async def test_notify_event_filtering(monkeypatch: pytest.MonkeyPatch):
    webhook_calls: list[str] = []
    email_calls: list[str] = []

    async def _fake_webhook(cls, title: str, message: str, **kwargs: Any):
        webhook_calls.append(title)
        return True, "HTTP 200"

    async def _fake_email(cls, to_address: str, subject: str, body_text: str, **kwargs: Any):
        email_calls.append(to_address)
        return True, "Sent"

    monkeypatch.setattr(NotificationService, "send_webhook", classmethod(_fake_webhook))
    monkeypatch.setattr(NotificationService, "send_email", classmethod(_fake_email))

    # All toggles disabled -> no dispatch
    res_off = await NotificationService.notify_event(
        "low_stock",
        "Low Stock",
        "Body",
        recipient_email="tech@example.com",
        cfg=_sample_cfg(on_low_stock=False),
    )
    assert res_off["dispatched"] is False
    assert res_off["reason"] == "event_disabled"
    assert webhook_calls == []
    assert email_calls == []

    # Enable low_stock -> dispatches both webhook & email
    res_on = await NotificationService.notify_event(
        "low_stock",
        "Low Stock",
        "Body",
        recipient_email="tech@example.com",
        cfg=_sample_cfg(on_low_stock=True),
    )
    assert res_on["dispatched"] is True
    assert webhook_calls == ["Low Stock"]
    assert email_calls == ["tech@example.com"]


@pytest.mark.asyncio
async def test_ask_beaker_propose_send_message_requires_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, factory, admin = await _setup_app(tmp_path, monkeypatch)
    sent_emails: list[tuple[str, str, str]] = []

    async def _fake_email(cls, to_address: str, subject: str, body_text: str, **kwargs: Any):
        sent_emails.append((to_address, subject, body_text))
        return True, "Sent"

    monkeypatch.setattr(NotificationService, "send_email", classmethod(_fake_email))

    try:
        from app.services.auth_service import CurrentUserContext

        ctx = CurrentUserContext(user=admin, role=None, auth_method="password")
        actions: list[Any] = []
        async with factory() as session:
            tool_res = await AssistantService.execute_tool(
                session=session,
                current_user=ctx,
                tool_name="propose_send_message",
                raw_args={
                    "recipient_name": "Alex",
                    "recipient_address": "alex@example.com",
                    "subject": "Overdue Multimeter",
                    "body": "Please return the Fluke 87V.",
                    "channel": "email",
                },
                proposed_actions_sink=actions,
            )
            assert tool_res["ok"] is True
            assert tool_res["status"] == "awaiting_user_confirmation"
            assert len(actions) == 1
            assert actions[0].action_type == "propose_send_message"
            # Must NOT have sent anything yet
            assert sent_emails == []

            # Confirm execution -> now sends
            exec_res = await AssistantService.confirm_and_execute_action(
                session=session,
                current_user=ctx,
                confirm_token=actions[0].confirm_token,
            )
            assert exec_res["ok"] is True
            assert len(sent_emails) == 1
            assert sent_emails[0][0] == "alex@example.com"
            assert sent_emails[0][1] == "Overdue Multimeter"
    finally:
        await dispose_engine()


@pytest.mark.asyncio
async def test_lending_due_date_and_overdue_deduplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import timedelta

    from app.models import Item, utcnow
    from app.services.lending_service import LendingService

    _, factory, admin = await _setup_app(tmp_path, monkeypatch)
    dispatched: list[tuple[str, str, str | None]] = []

    def _fake_schedule(
        cls,
        event_type: str,
        title: str,
        message: str,
        *,
        recipient_email: str | None = None,
        **kwargs: Any,
    ):
        dispatched.append((event_type, title, recipient_email))
        return None

    monkeypatch.setattr(NotificationService, "schedule_event", classmethod(_fake_schedule))

    try:
        async with factory() as session:
            admin.email = "admin@example.com"
            session.add(admin)
            await SettingsService.save_notification_settings(
                session,
                on_overdue_lending=True,
                lending_default_due_days=14,
            )

            item = Item(
                name="Fluke 87V",
                plugin_type="literature",
                unit="pcs",
                attributes={},
            )
            session.add(item)
            await session.commit()
            await session.refresh(item)
            assert item.id is not None

            # 1. Default due_date applied when omitted
            lent_item = await LendingService.lend(
                session,
                item_id=item.id,
                borrower_id=int(admin.id or 1),
                actor_id=int(admin.id or 1),
            )
            expected_default = (utcnow().date() + timedelta(days=14)).isoformat()
            assert (lent_item.attributes or {}).get("due_date") == expected_default

            # 2. Returning clears due_date & overdue_notified_at
            returned = await LendingService.give_back(
                session,
                item_id=item.id,
                actor_id=int(admin.id or 1),
            )
            assert "due_date" not in (returned.attributes or {})

            # 3. Explicit past due_date triggers overdue notification once (deduplicated)
            past_due = (utcnow().date() - timedelta(days=2)).isoformat()
            await LendingService.lend(
                session,
                item_id=item.id,
                borrower_id=int(admin.id or 1),
                actor_id=int(admin.id or 1),
                due_date=past_due,
            )

            first_count = await LendingService.notify_overdue_lendings(session)
            assert first_count == 1
            assert len(dispatched) == 1
            assert dispatched[0][0] == "overdue_lending"
            assert dispatched[0][2] == "admin@example.com"

            # Second run must NOT re-notify
            second_count = await LendingService.notify_overdue_lendings(session)
            assert second_count == 0
            assert len(dispatched) == 1
    finally:
        await dispose_engine()
