"""LoRa bridge service (:8571). Protect connects here as a UCP4 client after adoption."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from aiohttp import WSMsgType, web

from . import ucp4
from .identity import State, colon_mac, norm_mac
from .handshake import BridgeHandshake
from .lora import EntrySensor, USL_ENTRY_US_SYSID

LOG = logging.getLogger(__name__)
SIGNAL = {"rssi": -62, "snr": 9}


class Bridge:
    def __init__(
        self, state: State, sensors: dict[str, EntrySensor], cert_der: bytes, beacon_s: float = 60.0
    ) -> None:
        self.state = state
        self.cert_der = cert_der
        self.hs: BridgeHandshake | None = None
        self.sensors = sensors  # keyed by normalised mac
        self.beacon_s = beacon_s
        self.ws: web.WebSocketResponse | None = None
        self.added: set[str] = set()
        self.discovering = False
        self.authorized = False
        self.client_id: str | None = None
        self.on_sensor_changed: Callable[[EntrySensor], None] = lambda s: None
        self._beacon_task: asyncio.Task[None] | None = None
        self._send_lock = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self.ws is not None and not self.ws.closed and self.authorized

    # --- outbound -----------------------------------------------------------
    async def _send(self, wire: bytes) -> None:
        ws = self.ws
        if ws is None or ws.closed:
            return
        async with self._send_lock:
            await ws.send_bytes(wire)

    async def emit(self, name: str, body: dict[str, Any]) -> None:
        await self._send(ucp4.event(name, body))

    async def emit_discovery(self, s: EntrySensor) -> None:
        body: dict[str, Any] = {
            "adopted": s.adopted,
            "mac": colon_mac(s.mac),
            "signal": SIGNAL,
            "ssid": USL_ENTRY_US_SYSID,
        }
        if s.adopted and s.network_id is not None:
            body["networkId"] = s.network_id
        await self.emit("discoveryResult", body)

    async def device_message(self, s: EntrySensor, data: bytes) -> None:
        """Deliver a device->controller app-layer message (only if the device is added)."""
        if not self.connected or s.mac not in self.added:
            return
        await self.emit(
            "messageReceived", {"data": data.hex().upper(), "mac": colon_mac(s.mac), "signal": SIGNAL}
        )

    async def _beacons(self) -> None:
        while True:
            for s in list(self.sensors.values()):
                try:
                    await self.emit_discovery(s)
                    if s.adopted and s.mac in self.added:
                        await self.device_message(s, s.heartbeat())
                except Exception:  # noqa: BLE001
                    LOG.exception("beacon failed for %s", s.name)
            await asyncio.sleep(self.beacon_s)

    # --- inbound ------------------------------------------------------------
    async def handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(protocols=("ucp4",), max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        LOG.info("Protect connected to LoRa bridge from %s (proto=%s)", request.remote, ws.ws_protocol)
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        self.ws, self.authorized, self.added = ws, False, set()
        gw = self.state.gateway
        self.hs = BridgeHandshake(gw["bridge_id"], gw["anon_id"], self.cert_der)
        try:
            async for frame in ws:
                if frame.type == WSMsgType.BINARY:
                    raw = frame.data
                elif frame.type == WSMsgType.TEXT:
                    raw = frame.data.encode()
                else:
                    continue
                try:
                    hdr, body = ucp4.decode(raw)
                except Exception:  # noqa: BLE001
                    LOG.exception("bad UCP4 frame from Protect")
                    continue
                if hdr.get("type") == "request":
                    asyncio.create_task(self._handle_request(hdr, body))
                else:
                    LOG.debug("ignoring %s from Protect: %s", hdr.get("type"), hdr)
        finally:
            LOG.warning("Protect disconnected from LoRa bridge")
            if self.ws is ws:
                self.ws, self.authorized = None, False
                if self._beacon_task:
                    self._beacon_task.cancel()
                    self._beacon_task = None
        return ws

    async def _handle_request(self, hdr: dict[str, Any], body: Any) -> None:
        rid, action = hdr.get("id", ""), hdr.get("action", "")
        body = body if isinstance(body, dict) else {}
        LOG.info("bridge <- %s %s", action, _redact(action, body))
        result: dict[str, Any] = {}
        err, code = "", 0
        try:
            if action == "bridgeInfoGet":
                result = {"id": self.state.gateway["bridge_id"], "version": "9.9.9", "type": "lora"}
            elif action == "keyExchange":
                assert self.hs is not None
                result = {"key": self.hs.key_exchange(body["key"])}
            elif action == "authorize":
                assert self.hs is not None
                self.client_id = body.get("clientID")
                result = {"secret": self.hs.authorize(self.client_id or "", body.get("secret", ""))}
                LOG.info("authorize from console %s (session key %s)", self.client_id,
                         "verified" if self.hs.verified else "NOT verified")
                self.authorized = True
            elif action == "discoveryStart":
                self.discovering = True
                if self._beacon_task is None or self._beacon_task.done():
                    self._beacon_task = asyncio.create_task(self._beacons())
            elif action == "addDevice":
                mac = norm_mac(body["mac"])
                if mac in self.sensors:
                    self.added.add(mac)
                else:
                    err, code = "Unknown device", 15
            elif action == "removeDevice":
                self.added.discard(norm_mac(body["mac"]))
            elif action == "sendMessage":
                mac = norm_mac(body["mac"])
                s = self.sensors.get(mac)
                if s is None or mac not in self.added:
                    err, code = "Data exchange aborted with LoRa device", 16
                else:
                    asyncio.create_task(self._deliver(s, bytes.fromhex(body.get("data", ""))))
            else:
                LOG.warning("unhandled bridge action %s", action)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("bridge action %s failed", action)
            err, code = str(exc), 1
        await self._send(ucp4.response(rid, result, err, code))

    async def _deliver(self, s: EntrySensor, data: bytes) -> None:
        await asyncio.sleep(0.15)  # let the sendMessage response land first
        was_adopted = s.adopted
        replies = s.handle(data)
        if s.adopted != was_adopted or data[:1] == b"\x0e":
            self.on_sensor_changed(s)
        for r in replies:
            LOG.info("sensor %s -> %s", s.name, r.hex())
            await self.device_message(s, r)
        if was_adopted and not s.adopted:
            await self.emit_discovery(s)


def _redact(action: str, body: dict[str, Any]) -> dict[str, Any]:
    if action in ("authorize", "addDevice"):
        return {k: ("<redacted>" if k in ("secret", "key", "fallbackKey") else v) for k, v in body.items()}
    return body
