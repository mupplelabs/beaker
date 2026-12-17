"""Pick-by-Light hardware integration (ESP32 / ESP8266 NeoPixel shelf controllers).

Each ``StorageLocation.hardware_config`` may contain::

    {
        "host": "192.168.1.50",      # controller IP / hostname (falls back to global default)
        "box": 14,                    # bin / box number (``?b=<box>``)
        "leds": [6, 7],               # optional explicit LED strip indices
        "color": "#00e5ff",           # optional per-bin highlight color
        "transport": "http" | "mqtt", # optional override of the global transport
        "topic": "beaker/shelf-a"     # optional MQTT topic override
    }

HTTP controllers are addressed via ``GET http://<host>/?b=<box>`` (``?b=0`` turns all LEDs
off). MQTT controllers receive a JSON payload on ``<topic>``. MQTT support is optional and
only active when an MQTT client library (``aiomqtt``) is installed.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import StorageLocation
from app.services.settings_service import SettingsService

HardwareTransport = Literal["http", "mqtt"]

HARDWARE_SETTING_KEYS = (
    "hardware.transport",
    "hardware.default_host",
    "hardware.mqtt_host",
    "hardware.mqtt_port",
    "hardware.mqtt_topic",
    "hardware.default_color",
    "hardware.auto_off_seconds",
)

DEFAULT_LED_COLOR = "#00e5ff"
DEFAULT_MQTT_TOPIC = "beaker/pick-by-light"
HTTP_TIMEOUT_SECONDS = 3.0

_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]]+$")


class HardwareError(RuntimeError):
    """Raised when a controller cannot be reached or is misconfigured."""


@dataclass
class EffectiveHardwareConfig:
    transport: HardwareTransport = "http"
    default_host: str = ""
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_topic: str = DEFAULT_MQTT_TOPIC
    default_color: str = DEFAULT_LED_COLOR
    auto_off_seconds: int = 30


@dataclass
class HardwareTarget:
    location_id: int
    transport: HardwareTransport
    host: str
    box: int | None
    leds: list[int] = field(default_factory=list)
    color: str = DEFAULT_LED_COLOR
    topic: str = DEFAULT_MQTT_TOPIC


@dataclass
class HardwareTriggerResult:
    ok: bool
    location_id: int | None
    action: Literal["on", "off"]
    message: str
    transport: HardwareTransport | None = None
    endpoint: str = ""


def normalize_color(raw: Any, fallback: str = DEFAULT_LED_COLOR) -> str:
    match = _HEX_COLOR_RE.match(str(raw or "").strip())
    if not match:
        return fallback
    return f"#{match.group(1).lower()}"


def normalize_host(raw: Any) -> str:
    """Accept ``192.168.1.5``, ``esp32.local:8080`` or ``http://esp32.local/`` and normalize."""
    text = str(raw or "").strip()
    text = re.sub(r"^https?://", "", text, flags=re.IGNORECASE).strip().rstrip("/")
    text = text.split("/", 1)[0]
    if not text or not _HOST_RE.match(text):
        return ""
    return text


def parse_led_indices(raw: Any) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = re.split(r"[,\s;]+", str(raw))
    out: list[int] = []
    for p in parts:
        p = p.strip()
        if p.isdigit():
            val = int(p)
            if val not in out:
                out.append(val)
    return out


class LocationHardwareService:
    """Asynchronous HTTP / MQTT triggering for Pick-by-Light shelf controllers."""

    _auto_off_tasks: dict[str, asyncio.Task[Any]] = {}

    # ------------------------------------------------------------------ settings

    @staticmethod
    async def get_effective_config(session: AsyncSession) -> EffectiveHardwareConfig:
        rows = await SettingsService.get_all_db_rows(session)

        def _val(key: str, default: Any) -> Any:
            return rows[key].value_json if key in rows else default

        transport = str(_val("hardware.transport", "http")).strip().lower()
        try:
            port = int(_val("hardware.mqtt_port", 1883))
        except (TypeError, ValueError):
            port = 1883
        try:
            auto_off = int(_val("hardware.auto_off_seconds", 30))
        except (TypeError, ValueError):
            auto_off = 30
        return EffectiveHardwareConfig(
            transport="mqtt" if transport == "mqtt" else "http",
            default_host=normalize_host(_val("hardware.default_host", "")),
            mqtt_host=normalize_host(_val("hardware.mqtt_host", "")),
            mqtt_port=max(1, min(65535, port)),
            mqtt_topic=str(_val("hardware.mqtt_topic", DEFAULT_MQTT_TOPIC)).strip() or DEFAULT_MQTT_TOPIC,
            default_color=normalize_color(_val("hardware.default_color", DEFAULT_LED_COLOR)),
            auto_off_seconds=max(0, min(3600, auto_off)),
        )

    @staticmethod
    async def save_config(
        session: AsyncSession,
        *,
        transport: str,
        default_host: str,
        mqtt_host: str,
        mqtt_port: int,
        mqtt_topic: str,
        default_color: str,
        auto_off_seconds: int,
        user_id: int | None,
    ) -> None:
        await SettingsService.update_many(
            session,
            {
                "hardware.transport": "mqtt" if transport.strip().lower() == "mqtt" else "http",
                "hardware.default_host": normalize_host(default_host),
                "hardware.mqtt_host": normalize_host(mqtt_host),
                "hardware.mqtt_port": max(1, min(65535, int(mqtt_port or 1883))),
                "hardware.mqtt_topic": (mqtt_topic or "").strip() or DEFAULT_MQTT_TOPIC,
                "hardware.default_color": normalize_color(default_color),
                "hardware.auto_off_seconds": max(0, min(3600, int(auto_off_seconds or 0))),
            },
            user_id=user_id,
        )

    # ------------------------------------------------------------ per-location

    @staticmethod
    def build_location_config(
        *,
        host: str = "",
        box: str | int | None = "",
        leds: str | list[int] | None = "",
        color: str = "",
        transport: str = "",
        topic: str = "",
    ) -> dict[str, Any] | None:
        cfg: dict[str, Any] = {}
        clean_host = normalize_host(host)
        if clean_host:
            cfg["host"] = clean_host
        box_str = str(box if box is not None else "").strip()
        if box_str.isdigit() and int(box_str) > 0:
            cfg["box"] = int(box_str)
        led_list = parse_led_indices(leds)
        if led_list:
            cfg["leds"] = led_list
        if str(color or "").strip():
            cfg["color"] = normalize_color(color)
        if str(transport or "").strip().lower() in ("http", "mqtt"):
            cfg["transport"] = str(transport).strip().lower()
        if str(topic or "").strip():
            cfg["topic"] = str(topic).strip()
        if "box" not in cfg and "leds" not in cfg:
            return None
        return cfg

    @classmethod
    async def save_location_config(
        cls,
        session: AsyncSession,
        location_id: int,
        hardware_config: dict[str, Any] | None,
    ) -> StorageLocation:
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            raise ValueError(f"StorageLocation {location_id} not found")
        loc.hardware_config = hardware_config
        await session.commit()
        await session.refresh(loc)
        return loc

    @staticmethod
    def resolve_target(
        location: StorageLocation,
        cfg: EffectiveHardwareConfig,
    ) -> HardwareTarget | None:
        hw = location.hardware_config or {}
        if not isinstance(hw, dict) or location.id is None:
            return None
        box_raw = hw.get("box")
        box = int(box_raw) if str(box_raw or "").strip().isdigit() and int(box_raw) > 0 else None
        leds = parse_led_indices(hw.get("leds"))
        if box is None and not leds:
            return None
        transport_raw = str(hw.get("transport") or cfg.transport).strip().lower()
        transport: HardwareTransport = "mqtt" if transport_raw == "mqtt" else "http"
        host = normalize_host(hw.get("host")) or cfg.default_host
        if transport == "http" and not host:
            return None
        if transport == "mqtt" and not cfg.mqtt_host:
            return None
        return HardwareTarget(
            location_id=location.id,
            transport=transport,
            host=host,
            box=box,
            leds=leds,
            color=normalize_color(hw.get("color"), cfg.default_color),
            topic=str(hw.get("topic") or cfg.mqtt_topic).strip() or DEFAULT_MQTT_TOPIC,
        )

    @staticmethod
    def build_http_url(target: HardwareTarget, *, on: bool = True) -> str:
        base = f"http://{target.host}/"
        if not on:
            return f"{base}?b=0"
        params: list[str] = []
        if target.box is not None:
            params.append(f"b={target.box}")
        if target.leds:
            params.append("leds=" + ",".join(str(i) for i in target.leds))
        params.append("c=" + target.color.lstrip("#"))
        return base + "?" + "&".join(params)

    @staticmethod
    def build_mqtt_payload(target: HardwareTarget | None, *, on: bool = True) -> str:
        if not on or target is None:
            return json.dumps({"state": "off", "b": 0})
        return json.dumps(
            {
                "state": "on",
                "b": target.box or 0,
                "leds": target.leds,
                "color": target.color,
                "location_id": target.location_id,
            }
        )

    # -------------------------------------------------------------- transports

    @staticmethod
    async def _send_http(url: str) -> None:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(url)
            if resp.status_code >= 400:
                raise HardwareError(f"Controller responded with HTTP {resp.status_code}")

    @staticmethod
    async def _send_mqtt(host: str, port: int, topic: str, payload: str) -> None:
        try:
            import aiomqtt  # type: ignore[import-not-found]

            async with aiomqtt.Client(hostname=host, port=port, timeout=HTTP_TIMEOUT_SECONDS) as client:  # pragma: no cover
                await client.publish(topic, payload=payload)
            return
        except ImportError:
            pass
        from app.services.integrations._mqtt import MqttTransportError, mqtt_publish_messages

        try:
            await mqtt_publish_messages(
                host=host,
                port=port,
                messages=[(topic, payload, False)],
                timeout=HTTP_TIMEOUT_SECONDS,
            )
        except MqttTransportError as exc:
            raise HardwareError(str(exc)) from exc

    @classmethod
    async def _dispatch(
        cls,
        target: HardwareTarget,
        cfg: EffectiveHardwareConfig,
        *,
        on: bool,
    ) -> HardwareTriggerResult:
        action: Literal["on", "off"] = "on" if on else "off"
        if target.transport == "mqtt":
            endpoint = f"mqtt://{cfg.mqtt_host}:{cfg.mqtt_port}/{target.topic}"
            sender = cls._send_mqtt(cfg.mqtt_host, cfg.mqtt_port, target.topic, cls.build_mqtt_payload(target, on=on))
        else:
            endpoint = cls.build_http_url(target, on=on)
            sender = cls._send_http(endpoint)
        try:
            await sender
        except (HardwareError, httpx.HTTPError, OSError) as exc:
            return HardwareTriggerResult(
                ok=False,
                location_id=target.location_id,
                action=action,
                message=str(exc) or exc.__class__.__name__,
                transport=target.transport,
                endpoint=endpoint,
            )
        return HardwareTriggerResult(
            ok=True,
            location_id=target.location_id,
            action=action,
            message="ok",
            transport=target.transport,
            endpoint=endpoint,
        )

    # ---------------------------------------------------------------- triggers

    @classmethod
    async def illuminate_location(
        cls,
        session: AsyncSession,
        location_id: int,
        *,
        schedule_auto_off: bool = True,
    ) -> HardwareTriggerResult:
        results = await cls.illuminate_locations(
            session, [location_id], schedule_auto_off=schedule_auto_off
        )
        return results[0]

    @classmethod
    async def illuminate_locations(
        cls,
        session: AsyncSession,
        location_ids: list[int],
        *,
        schedule_auto_off: bool = True,
    ) -> list[HardwareTriggerResult]:
        cfg = await cls.get_effective_config(session)
        ha_cfg = await SettingsService.get_effective_ha_config(session)
        unique_ids = list(dict.fromkeys(int(i) for i in location_ids))
        results: list[HardwareTriggerResult | None] = [None] * len(unique_ids)
        jobs: list[tuple[int, HardwareTarget, StorageLocation]] = []
        for idx, loc_id in enumerate(unique_ids):
            loc = await session.get(StorageLocation, loc_id)
            if loc is None:
                results[idx] = HardwareTriggerResult(False, loc_id, "on", "not_found")
                continue
            target = cls.resolve_target(loc, cfg)
            if target is None:
                results[idx] = HardwareTriggerResult(False, loc_id, "on", "not_configured")
                continue
            jobs.append((idx, target, loc))

        dispatched = await asyncio.gather(*(cls._dispatch(t, cfg, on=True) for _, t, _ in jobs))
        from app.services.integrations.home_assistant_service import HomeAssistantService

        for (idx, target, loc), res in zip(jobs, dispatched):
            results[idx] = res
            if res.ok and schedule_auto_off and cfg.auto_off_seconds > 0:
                cls._schedule_auto_off(target, cfg)
            HomeAssistantService.schedule_event_from_cfg(
                ha_cfg,
                "pick_by_light",
                {
                    "action": "on",
                    "location_id": loc.id,
                    "location_code": loc.code or "",
                    "location_name": loc.name,
                    "box": target.box,
                    "leds": target.leds,
                    "color": target.color,
                    "controller_ok": res.ok,
                },
            )
        return [r for r in results if r is not None]

    @classmethod
    async def turn_off_location(cls, session: AsyncSession, location_id: int) -> HardwareTriggerResult:
        cfg = await cls.get_effective_config(session)
        ha_cfg = await SettingsService.get_effective_ha_config(session)
        loc = await session.get(StorageLocation, location_id)
        if loc is None:
            return HardwareTriggerResult(False, location_id, "off", "not_found")
        target = cls.resolve_target(loc, cfg)
        if target is None:
            return HardwareTriggerResult(False, location_id, "off", "not_configured")
        cls._cancel_auto_off(cls._target_key(target))
        res = await cls._dispatch(target, cfg, on=False)
        from app.services.integrations.home_assistant_service import HomeAssistantService

        HomeAssistantService.schedule_event_from_cfg(
            ha_cfg,
            "pick_by_light",
            {
                "action": "off",
                "location_id": loc.id,
                "location_code": loc.code or "",
                "location_name": loc.name,
                "controller_ok": res.ok,
            },
        )
        return res

    @classmethod
    async def turn_off_all(cls, session: AsyncSession) -> list[HardwareTriggerResult]:
        """Send ``?b=0`` to every known controller (and an MQTT off broadcast)."""
        cfg = await cls.get_effective_config(session)
        cls.cancel_all_auto_off()
        targets: dict[str, HardwareTarget] = {}
        if cfg.default_host:
            targets[f"http:{cfg.default_host}"] = HardwareTarget(0, "http", cfg.default_host, None)
        locs = (
            await session.execute(select(StorageLocation).where(StorageLocation.hardware_config.is_not(None)))
        ).scalars().all()
        for loc in locs:
            t = cls.resolve_target(loc, cfg)
            if t is None:
                continue
            key = f"mqtt:{t.topic}" if t.transport == "mqtt" else f"http:{t.host}"
            targets.setdefault(key, HardwareTarget(0, t.transport, t.host, None, topic=t.topic))
        if cfg.transport == "mqtt" and cfg.mqtt_host:
            targets.setdefault(
                f"mqtt:{cfg.mqtt_topic}",
                HardwareTarget(0, "mqtt", "", None, topic=cfg.mqtt_topic),
            )
        if not targets:
            return [HardwareTriggerResult(False, None, "off", "not_configured")]
        results = await asyncio.gather(*(cls._dispatch(t, cfg, on=False) for t in targets.values()))
        for r in results:
            r.location_id = None
        return list(results)

    @classmethod
    async def test_default_controller(cls, session: AsyncSession) -> HardwareTriggerResult:
        """Light box 1 on the global default controller (no auto-off)."""
        cfg = await cls.get_effective_config(session)
        if cfg.transport == "mqtt":
            if not cfg.mqtt_host:
                return HardwareTriggerResult(False, None, "on", "not_configured")
            target = HardwareTarget(0, "mqtt", "", 1, color=cfg.default_color, topic=cfg.mqtt_topic)
        else:
            if not cfg.default_host:
                return HardwareTriggerResult(False, None, "on", "not_configured")
            target = HardwareTarget(0, "http", cfg.default_host, 1, color=cfg.default_color)
        result = await cls._dispatch(target, cfg, on=True)
        result.location_id = None
        return result

    # ---------------------------------------------------------------- auto-off

    @staticmethod
    def _target_key(target: HardwareTarget) -> str:
        return f"{target.transport}:{target.host or target.topic}:{target.location_id}"

    @classmethod
    def _cancel_auto_off(cls, key: str) -> None:
        task = cls._auto_off_tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()

    @classmethod
    def cancel_all_auto_off(cls) -> None:
        for key in list(cls._auto_off_tasks):
            cls._cancel_auto_off(key)

    @classmethod
    def pending_auto_off_count(cls) -> int:
        return sum(1 for t in cls._auto_off_tasks.values() if not t.done())

    @classmethod
    def _schedule_auto_off(cls, target: HardwareTarget, cfg: EffectiveHardwareConfig) -> None:
        key = cls._target_key(target)
        cls._cancel_auto_off(key)

        async def _runner() -> None:
            try:
                await asyncio.sleep(cfg.auto_off_seconds)
                await cls._dispatch(target, cfg, on=False)
            except asyncio.CancelledError:  # pragma: no cover - cancellation path
                pass
            finally:
                if cls._auto_off_tasks.get(key) is task:
                    cls._auto_off_tasks.pop(key, None)

        task = asyncio.get_running_loop().create_task(_runner())
        cls._auto_off_tasks[key] = task
