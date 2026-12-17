"""Home Assistant Smart-Home Integration via MQTT Discovery/Publish & Outgoing Webhooks (#17).

Opt-in (`HA_ENABLED=false` default). Strictly fault-tolerant: every MQTT or HTTP webhook call
executes asynchronously with a hard 3.0-second timeout and swallows transport errors so regular
inventory bookings or Pick-by-Light actions are never delayed or aborted.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session_factory
from app.models.entities import utcnow
from app.services.integrations._mqtt import MqttTransportError, mqtt_publish_messages
from app.services.settings_service import EffectiveHomeAssistantConfig, SettingsService

logger = logging.getLogger(__name__)

HA_TIMEOUT_SECONDS = 3.0

MqttPublisherFn = Callable[..., Awaitable[None]]


@dataclass
class HomeAssistantDeliveryResult:
    ok: bool
    skipped: bool
    event_type: str
    mqtt_ok: bool | None = None
    webhook_ok: bool | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "skipped": self.skipped,
            "event_type": self.event_type,
            "mqtt_ok": self.mqtt_ok,
            "webhook_ok": self.webhook_ok,
            "detail": self.detail,
        }


class HomeAssistantService:
    """Non-blocking Home Assistant MQTT Auto-Discovery, event publisher, and webhook dispatcher."""

    _mqtt_publisher_override: MqttPublisherFn | None = None
    _http_transport_override: httpx.AsyncBaseTransport | None = None
    _background_tasks: set[asyncio.Task[Any]] = set()

    @classmethod
    def set_test_overrides(
        cls,
        *,
        mqtt_publisher: MqttPublisherFn | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cls._mqtt_publisher_override = mqtt_publisher
        cls._http_transport_override = http_transport

    @staticmethod
    def build_discovery_messages(
        cfg: EffectiveHomeAssistantConfig,
    ) -> list[tuple[str, str, bool]]:
        """Build retained Home Assistant MQTT Discovery definitions for Beaker sensors."""
        disc = cfg.discovery_prefix.strip("/") or "homeassistant"
        prefix = cfg.topic_prefix.strip("/") or "beaker"
        device_info = {
            "identifiers": ["beaker_workshop_inventory"],
            "name": "BEAKER Workshop Inventory",
            "manufacturer": "mupplelabs",
            "model": "BEAKER Smart-Shelf & Inventory",
        }
        entities: list[tuple[str, dict[str, Any]]] = [
            (
                f"{disc}/sensor/beaker_low_stock/config",
                {
                    "name": "Beaker Last Low Stock Item",
                    "unique_id": "beaker_last_low_stock_item",
                    "state_topic": f"{prefix}/events/low_stock",
                    "value_template": "{{ value_json.item_name | default('ok') }}",
                    "json_attributes_topic": f"{prefix}/events/low_stock",
                    "icon": "mdi:package-variant-closed-alert",
                    "device": device_info,
                },
            ),
            (
                f"{disc}/sensor/beaker_restock/config",
                {
                    "name": "Beaker Restock Event",
                    "unique_id": "beaker_restock_event",
                    "state_topic": f"{prefix}/events/restock",
                    "value_template": "{{ value_json.restock_status | default('OK') }}",
                    "json_attributes_topic": f"{prefix}/events/restock",
                    "icon": "mdi:cart-arrow-down",
                    "device": device_info,
                },
            ),
            (
                f"{disc}/sensor/beaker_pick_by_light/config",
                {
                    "name": "Beaker Pick-by-Light Trigger",
                    "unique_id": "beaker_pick_by_light_trigger",
                    "state_topic": f"{prefix}/events/pick_by_light",
                    "value_template": "{{ value_json.location_name | default('idle') }}",
                    "json_attributes_topic": f"{prefix}/events/pick_by_light",
                    "icon": "mdi:led-strip-variant",
                    "device": device_info,
                },
            ),
        ]
        return [(topic, json.dumps(payload), True) for topic, payload in entities]

    @classmethod
    async def _publish_mqtt(
        cls,
        cfg: EffectiveHomeAssistantConfig,
        messages: Sequence[tuple[str, str, bool]],
    ) -> tuple[bool, str]:
        publisher = cls._mqtt_publisher_override or mqtt_publish_messages
        try:
            await asyncio.wait_for(
                publisher(
                    host=cfg.mqtt_host,
                    port=cfg.mqtt_port,
                    messages=list(messages),
                    username=cfg.mqtt_username,
                    password=cfg.mqtt_password,
                    use_tls=False,
                    timeout=HA_TIMEOUT_SECONDS,
                ),
                timeout=HA_TIMEOUT_SECONDS + 0.2,
            )
            return True, "mqtt_ok"
        except (MqttTransportError, TimeoutError, asyncio.TimeoutError, OSError, Exception) as exc:
            logger.warning("Home Assistant MQTT publish failed (non-blocking): %s", exc)
            return False, f"mqtt_error: {exc}"

    @classmethod
    async def _post_webhook(
        cls,
        cfg: EffectiveHomeAssistantConfig,
        envelope: dict[str, Any],
    ) -> tuple[bool, str]:
        body_bytes = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "BEAKER-SmartHome/1.0",
        }
        if cfg.webhook_secret:
            digest = hmac.new(
                cfg.webhook_secret.encode("utf-8"),
                body_bytes,
                hashlib.sha256,
            ).hexdigest()
            headers["X-Beaker-Signature"] = f"sha256={digest}"
            headers["Authorization"] = f"Bearer {cfg.webhook_secret}"

        try:
            async with httpx.AsyncClient(
                timeout=HA_TIMEOUT_SECONDS,
                transport=cls._http_transport_override,
            ) as client:
                resp = await asyncio.wait_for(
                    client.post(cfg.webhook_url, content=body_bytes, headers=headers),
                    timeout=HA_TIMEOUT_SECONDS + 0.2,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "Home Assistant webhook returned HTTP %s (non-blocking)", resp.status_code
                    )
                    return False, f"webhook_http_{resp.status_code}"
                return True, f"webhook_http_{resp.status_code}"
        except (httpx.HTTPError, TimeoutError, asyncio.TimeoutError, OSError, Exception) as exc:
            logger.warning("Home Assistant webhook failed (non-blocking): %s", exc)
            return False, f"webhook_error: {exc}"

    @classmethod
    async def publish_discovery(
        cls,
        session: AsyncSession,
        *,
        force: bool = False,
    ) -> HomeAssistantDeliveryResult:
        cfg = await SettingsService.get_effective_ha_config(session)
        if not cfg.enabled and not force:
            return HomeAssistantDeliveryResult(
                ok=False, skipped=True, event_type="discovery", detail="ha_disabled"
            )
        if not cfg.has_mqtt:
            return HomeAssistantDeliveryResult(
                ok=False, skipped=True, event_type="discovery", detail="mqtt_not_configured"
            )
        msgs = cls.build_discovery_messages(cfg)
        ok, detail = await cls._publish_mqtt(cfg, msgs)
        return HomeAssistantDeliveryResult(
            ok=ok,
            skipped=False,
            event_type="discovery",
            mqtt_ok=ok,
            webhook_ok=None,
            detail=detail,
        )

    @classmethod
    async def emit_event(
        cls,
        cfg: EffectiveHomeAssistantConfig,
        event_type: str,
        data: dict[str, Any],
        *,
        force: bool = False,
    ) -> HomeAssistantDeliveryResult:
        """Dispatch an event via MQTT and/or Webhook with strict 3s timeout and full fault isolation."""
        if not cfg.enabled and not force:
            return HomeAssistantDeliveryResult(
                ok=False, skipped=True, event_type=event_type, detail="ha_disabled"
            )
        if event_type in ("low_stock", "restock") and not cfg.notify_low_stock and not force:
            return HomeAssistantDeliveryResult(
                ok=False, skipped=True, event_type=event_type, detail="event_filtered"
            )
        if event_type == "pick_by_light" and not cfg.notify_pick_by_light and not force:
            return HomeAssistantDeliveryResult(
                ok=False, skipped=True, event_type=event_type, detail="event_filtered"
            )
        if not cfg.has_mqtt and not cfg.has_webhook:
            return HomeAssistantDeliveryResult(
                ok=False,
                skipped=True,
                event_type=event_type,
                detail="no_transport_configured",
            )

        now_iso = utcnow().isoformat()
        envelope: dict[str, Any] = {
            "event": event_type,
            "source": "beaker",
            "timestamp": now_iso,
            **data,
        }

        coros: list[Awaitable[tuple[str, bool, str]]] = []
        if cfg.has_mqtt:
            prefix = cfg.topic_prefix.strip("/") or "beaker"
            topic = f"{prefix}/events/{event_type}"
            payload_str = json.dumps(envelope, ensure_ascii=False)

            async def _run_mqtt() -> tuple[str, bool, str]:
                ok, det = await cls._publish_mqtt(cfg, [(topic, payload_str, False)])
                return ("mqtt", ok, det)

            coros.append(_run_mqtt())

        if cfg.has_webhook:

            async def _run_hook() -> tuple[str, bool, str]:
                ok, det = await cls._post_webhook(cfg, envelope)
                return ("webhook", ok, det)

            coros.append(_run_hook())

        outcomes = await asyncio.gather(*coros, return_exceptions=True)
        mqtt_ok: bool | None = None
        webhook_ok: bool | None = None
        details: list[str] = []
        for res in outcomes:
            if isinstance(res, Exception):
                details.append(f"error: {res}")
                continue
            kind, flag, det = res
            details.append(det)
            if kind == "mqtt":
                mqtt_ok = flag
            elif kind == "webhook":
                webhook_ok = flag

        any_ok = bool(mqtt_ok or webhook_ok)
        return HomeAssistantDeliveryResult(
            ok=any_ok,
            skipped=False,
            event_type=event_type,
            mqtt_ok=mqtt_ok,
            webhook_ok=webhook_ok,
            detail="; ".join(details),
        )

    @classmethod
    async def emit_event_with_session(
        cls,
        session: AsyncSession,
        event_type: str,
        data: dict[str, Any],
        *,
        force: bool = False,
    ) -> HomeAssistantDeliveryResult:
        cfg = await SettingsService.get_effective_ha_config(session)
        return await cls.emit_event(cfg, event_type, data, force=force)

    @classmethod
    def schedule_event_from_cfg(
        cls,
        cfg: EffectiveHomeAssistantConfig,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        """Fire-and-forget dispatch when `cfg` was already loaded in the current session."""
        if not cfg.enabled or (not cfg.has_mqtt and not cfg.has_webhook):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(cls._safe_emit_cfg(cfg, event_type, data))
        cls._background_tasks.add(task)
        task.add_done_callback(cls._background_tasks.discard)

    @classmethod
    def schedule_event(cls, event_type: str, data: dict[str, Any]) -> None:
        """Fire-and-forget dispatch opening an independent short-lived DB session for settings."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(cls._safe_emit_bg(event_type, data))
        cls._background_tasks.add(task)
        task.add_done_callback(cls._background_tasks.discard)

    @classmethod
    async def _safe_emit_cfg(
        cls,
        cfg: EffectiveHomeAssistantConfig,
        event_type: str,
        data: dict[str, Any],
    ) -> None:
        try:
            await cls.emit_event(cfg, event_type, data)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.debug("Swallowed Home Assistant background emit error: %s", exc)

    @classmethod
    async def _safe_emit_bg(cls, event_type: str, data: dict[str, Any]) -> None:
        try:
            factory = get_session_factory()
            async with factory() as bg_session:
                cfg = await SettingsService.get_effective_ha_config(bg_session)
            if not cfg.enabled:
                return
            await cls.emit_event(cfg, event_type, data)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.debug("Swallowed Home Assistant background session error: %s", exc)
