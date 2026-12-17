"""Minimal zero-dependency async MQTT v3.1.1 helper with strict 3-second timeouts.

Supports QoS-0 PUBLISH (with optional retain) and single-packet SUBSCRIBE/poll over TCP or TLS
(including LAN Bambu Lab brokers on port 8883 with self-signed certificates), so Beaker runs
offline in `.venv` without requiring extra native packages.
"""

from __future__ import annotations

import asyncio
import ssl
import struct
import uuid
from typing import Sequence

DEFAULT_MQTT_TIMEOUT_SECONDS = 3.0


class MqttTransportError(RuntimeError):
    """Raised when an MQTT broker connection, handshake, or publish fails."""


def _encode_remaining_length(length: int) -> bytes:
    out = bytearray()
    val = length
    while True:
        encoded = val % 128
        val //= 128
        if val > 0:
            encoded |= 0x80
        out.append(encoded)
        if val == 0:
            break
    return bytes(out)


def _encode_utf8(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _build_connect_packet(
    client_id: str,
    *,
    username: str = "",
    password: str = "",
    keepalive: int = 15,
) -> bytes:
    var_header = _encode_utf8("MQTT") + bytes([0x04])  # Protocol Level 4 (MQTT 3.1.1)
    flags = 0x02  # Clean Session
    payload = _encode_utf8(client_id)
    if username:
        flags |= 0x80
        payload += _encode_utf8(username)
        if password:
            flags |= 0x40
            payload += _encode_utf8(password)
    var_header += bytes([flags]) + struct.pack("!H", keepalive)
    body = var_header + payload
    return bytes([0x10]) + _encode_remaining_length(len(body)) + body


def _build_publish_packet(topic: str, payload: str | bytes, *, retain: bool = False) -> bytes:
    raw_payload = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    body = _encode_utf8(topic) + raw_payload
    header_byte = 0x30 | (0x01 if retain else 0x00)
    return bytes([header_byte]) + _encode_remaining_length(len(body)) + body


def _build_subscribe_packet(packet_id: int, topic: str) -> bytes:
    body = struct.pack("!H", packet_id) + _encode_utf8(topic) + bytes([0x00])  # QoS 0
    return bytes([0x82]) + _encode_remaining_length(len(body)) + body


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = await reader.readexactly(1)
    packet_type = first[0]
    multiplier = 1
    rem_len = 0
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        rem_len += (b & 0x7F) * multiplier
        if (b & 0x80) == 0:
            break
        multiplier *= 128
    body = await reader.readexactly(rem_len) if rem_len > 0 else b""
    return packet_type, body


def _make_ssl_context(*, allow_self_signed: bool = True) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if allow_self_signed:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def mqtt_publish_messages(
    *,
    host: str,
    port: int = 1883,
    messages: Sequence[tuple[str, str, bool]],
    username: str = "",
    password: str = "",
    use_tls: bool = False,
    allow_self_signed: bool = True,
    timeout: float = DEFAULT_MQTT_TIMEOUT_SECONDS,
    open_connection_fn: Any = None,
) -> None:
    """Connect to an MQTT 3.1.1 broker and publish `(topic, payload, retain)` tuples within `timeout`."""
    clean_host = (host or "").strip()
    if not clean_host:
        raise MqttTransportError("MQTT host is empty")
    if not messages:
        return

    conn_fn = open_connection_fn or asyncio.open_connection

    async def _op() -> None:
        ssl_ctx = _make_ssl_context(allow_self_signed=allow_self_signed) if use_tls else None
        reader, writer = await conn_fn(clean_host, int(port), ssl=ssl_ctx)
        try:
            client_id = f"beaker-{uuid.uuid4().hex[:10]}"
            writer.write(
                _build_connect_packet(client_id, username=username, password=password, keepalive=10)
            )
            await writer.drain()
            pkt_type, body = await _read_packet(reader)
            if (pkt_type & 0xF0) != 0x20 or len(body) < 2 or body[1] != 0:
                code = body[1] if len(body) >= 2 else -1
                raise MqttTransportError(f"MQTT CONNACK rejected (code={code})")
            for topic, payload, retain in messages:
                writer.write(_build_publish_packet(topic, payload, retain=retain))
            writer.write(bytes([0xE0, 0x00]))  # DISCONNECT
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    try:
        await asyncio.wait_for(_op(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise MqttTransportError(f"MQTT publish timed out after {timeout:.1f}s") from exc
    except OSError as exc:
        raise MqttTransportError(f"MQTT connection failed: {exc}") from exc


async def mqtt_poll_single_report(
    *,
    host: str,
    port: int = 8883,
    subscribe_topic: str,
    request_topic: str | None = None,
    request_payload: str | None = None,
    username: str = "",
    password: str = "",
    use_tls: bool = True,
    allow_self_signed: bool = True,
    timeout: float = DEFAULT_MQTT_TIMEOUT_SECONDS,
) -> str:
    """Subscribe to `subscribe_topic`, optionally publish a request, and return the first PUBLISH body."""
    clean_host = (host or "").strip()
    if not clean_host:
        raise MqttTransportError("MQTT host is empty")

    async def _op() -> str:
        ssl_ctx = _make_ssl_context(allow_self_signed=allow_self_signed) if use_tls else None
        reader, writer = await asyncio.open_connection(clean_host, int(port), ssl=ssl_ctx)
        try:
            client_id = f"beaker-ams-{uuid.uuid4().hex[:8]}"
            writer.write(
                _build_connect_packet(client_id, username=username, password=password, keepalive=10)
            )
            await writer.drain()
            pkt_type, body = await _read_packet(reader)
            if (pkt_type & 0xF0) != 0x20 or len(body) < 2 or body[1] != 0:
                code = body[1] if len(body) >= 2 else -1
                raise MqttTransportError(f"MQTT CONNACK rejected (code={code})")

            writer.write(_build_subscribe_packet(1, subscribe_topic))
            if request_topic and request_payload:
                writer.write(_build_publish_packet(request_topic, request_payload, retain=False))
            await writer.drain()

            for _ in range(12):
                p_type, p_body = await _read_packet(reader)
                high = p_type & 0xF0
                if high == 0x90:  # SUBACK
                    continue
                if high == 0x30 and len(p_body) >= 2:  # PUBLISH
                    topic_len = struct.unpack("!H", p_body[:2])[0]
                    offset = 2 + topic_len
                    qos = (p_type >> 1) & 0x03
                    if qos > 0:
                        offset += 2
                    payload_bytes = p_body[offset:]
                    writer.write(bytes([0xE0, 0x00]))
                    await writer.drain()
                    return payload_bytes.decode("utf-8", errors="replace")
            raise MqttTransportError("No MQTT report message received")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    try:
        return await asyncio.wait_for(_op(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise MqttTransportError(f"MQTT poll timed out after {timeout:.1f}s") from exc
    except OSError as exc:
        raise MqttTransportError(f"MQTT connection failed: {exc}") from exc
