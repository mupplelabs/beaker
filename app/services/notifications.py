"""Lightweight, opt-in NotificationService (SMTP email + generic Webhook/Push).

Zero external dependencies beyond `httpx` (already in stack) and Python stdlib
`smtplib` / `email.message` executed via `asyncio.to_thread` so the FastAPI
event loop is never blocked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session_factory
from app.services.settings_service import EffectiveNotificationConfig, SettingsService

logger = logging.getLogger(__name__)

EVENT_TOGGLE_MAP: dict[str, str] = {
    "low_stock": "on_low_stock",
    "overdue_lending": "on_overdue_lending",
    "ams_unknown_spool": "on_ams_unknown_spool",
    "project_task_created": "on_project_task_created",
    "project_task_overdue": "on_project_task_overdue",
}


def _send_smtp_sync(cfg: EffectiveNotificationConfig, msg: EmailMessage) -> None:
    """Blocking SMTP send helper executed inside ``asyncio.to_thread``."""
    host = cfg.smtp_host.strip()
    port = int(cfg.smtp_port or 587)
    sec = (cfg.smtp_security or "starttls").strip().lower()
    timeout = 10

    if sec == "ssl":
        ctx = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as server:
            if cfg.smtp_user:
                server.login(cfg.smtp_user, cfg.smtp_password)
            server.send_message(msg)
        return

    with smtplib.SMTP(host, port, timeout=timeout) as server:
        if sec == "starttls":
            ctx = ssl.create_default_context()
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        if cfg.smtp_user:
            server.login(cfg.smtp_user, cfg.smtp_password)
        server.send_message(msg)


class NotificationService:
    """Opt-in notification dispatcher for generic webhooks and SMTP email."""

    _background_tasks: set[asyncio.Task[Any]] = set()

    @classmethod
    async def _load_cfg(
        cls,
        *,
        cfg: EffectiveNotificationConfig | None = None,
        session: AsyncSession | None = None,
    ) -> EffectiveNotificationConfig:
        if cfg is not None:
            return cfg
        if session is not None:
            return await SettingsService.get_effective_notification_config(session)
        async with get_session_factory()() as bg_session:
            return await SettingsService.get_effective_notification_config(bg_session)

    @staticmethod
    def _parse_headers(raw_json: str) -> tuple[dict[str, str], str | None]:
        raw = (raw_json or "").strip()
        if not raw:
            return {}, None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError) as exc:
            return {}, f"Invalid webhook headers JSON: {exc}"
        if not isinstance(parsed, dict):
            return {}, "Webhook headers JSON must be an object"
        return {str(k): str(v) for k, v in parsed.items() if str(k).strip()}, None

    @classmethod
    async def send_webhook(
        cls,
        title: str,
        message: str,
        payload: dict[str, Any] | None = None,
        *,
        cfg: EffectiveNotificationConfig | None = None,
        session: AsyncSession | None = None,
        ignore_enabled: bool = False,
    ) -> tuple[bool, str]:
        """Send an asynchronous webhook/push request with a short timeout."""
        eff = await cls._load_cfg(cfg=cfg, session=session)
        if not ignore_enabled and not eff.webhook_enabled:
            return False, "Webhook notifications are disabled"
        url = (eff.webhook_url or "").strip()
        if not url:
            return False, "Webhook URL is not configured"
        if not url.startswith(("http://", "https://")):
            return False, "Webhook URL must start with http:// or https://"

        headers, hdr_err = cls._parse_headers(eff.webhook_headers_json)
        if hdr_err:
            return False, hdr_err

        method = (eff.webhook_method or "POST").strip().upper()
        body_payload: dict[str, Any] = {
            "title": title,
            "message": message,
            "text": f"{title}: {message}" if title else message,
            "content": f"**{title}**\n{message}" if title else message,
            "payload": payload or {},
        }

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                if method == "GET":
                    params: dict[str, str] = {"title": title, "message": message}
                    if payload:
                        for k, v in payload.items():
                            if isinstance(v, (str, int, float, bool)):
                                params[str(k)] = str(v)
                    resp = await client.get(url, params=params, headers=headers)
                else:
                    resp = await client.post(url, json=body_payload, headers=headers)
            if 200 <= resp.status_code < 300:
                return True, f"HTTP {resp.status_code}"
            return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
        except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError, OSError, Exception) as exc:
            logger.warning("Notification webhook failed (%s): %s", url, exc)
            return False, str(exc)

    @classmethod
    async def send_email(
        cls,
        to_address: str,
        subject: str,
        body_text: str,
        *,
        cfg: EffectiveNotificationConfig | None = None,
        session: AsyncSession | None = None,
        ignore_enabled: bool = False,
    ) -> tuple[bool, str]:
        """Send an email via SMTP in a worker thread so the event loop stays responsive."""
        eff = await cls._load_cfg(cfg=cfg, session=session)
        if not ignore_enabled and not eff.smtp_enabled:
            return False, "SMTP notifications are disabled"
        if not eff.smtp_host.strip():
            return False, "SMTP host is not configured"
        if not eff.smtp_from.strip():
            return False, "SMTP sender address is not configured"
        recipient = (to_address or "").strip()
        if not recipient or "@" not in recipient:
            return False, "Valid recipient email address is required"

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = eff.smtp_from.strip()
        msg["To"] = recipient
        msg.set_content(body_text or "")

        try:
            await asyncio.to_thread(_send_smtp_sync, eff, msg)
            return True, f"Sent to {recipient}"
        except (smtplib.SMTPException, OSError, TimeoutError, asyncio.TimeoutError, Exception) as exc:
            logger.warning("Notification email failed (%s -> %s): %s", eff.smtp_host, recipient, exc)
            return False, str(exc)

    @classmethod
    def is_event_enabled(cls, cfg: EffectiveNotificationConfig, event_type: str) -> bool:
        attr = EVENT_TOGGLE_MAP.get((event_type or "").strip())
        if not attr:
            return False
        return bool(getattr(cfg, attr, False))

    @classmethod
    async def notify_event(
        cls,
        event_type: str,
        title: str,
        message: str,
        *,
        recipient_email: str | None = None,
        payload: dict[str, Any] | None = None,
        cfg: EffectiveNotificationConfig | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any]:
        """Check event toggle and dispatch enabled channels without raising."""
        try:
            eff = await cls._load_cfg(cfg=cfg, session=session)
        except Exception as exc:
            logger.warning("Notification config load failed: %s", exc)
            return {"dispatched": False, "reason": "config_error", "error": str(exc)}

        if not cls.is_event_enabled(eff, event_type):
            return {"dispatched": False, "reason": "event_disabled"}

        results: dict[str, Any] = {"dispatched": False, "event_type": event_type}
        tasks: list[tuple[str, Any]] = []
        if eff.has_webhook:
            tasks.append(("webhook", cls.send_webhook(title, message, payload=payload, cfg=eff)))
        if eff.has_smtp and recipient_email and "@" in recipient_email:
            tasks.append(("email", cls.send_email(recipient_email, title, message, cfg=eff)))

        if not tasks:
            results["reason"] = "no_channel_configured"
            return results

        outcomes = await asyncio.gather(*(coro for _, coro in tasks), return_exceptions=True)
        for (channel, _), outcome in zip(tasks, outcomes):
            if isinstance(outcome, Exception):
                results[channel] = {"ok": False, "detail": str(outcome)}
            else:
                ok, detail = outcome
                results[channel] = {"ok": ok, "detail": detail}
                if ok:
                    results["dispatched"] = True
        return results

    @classmethod
    def schedule_event(
        cls,
        event_type: str,
        title: str,
        message: str,
        *,
        recipient_email: str | None = None,
        payload: dict[str, Any] | None = None,
        cfg: EffectiveNotificationConfig | None = None,
    ) -> asyncio.Task[Any] | None:
        """Fire-and-forget background dispatch; never blocks caller workflows."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _runner() -> None:
            try:
                await cls.notify_event(
                    event_type,
                    title,
                    message,
                    recipient_email=recipient_email,
                    payload=payload,
                    cfg=cfg,
                )
            except Exception:
                pass

        task = loop.create_task(_runner())
        cls._background_tasks.add(task)
        task.add_done_callback(cls._background_tasks.discard)
        return task
