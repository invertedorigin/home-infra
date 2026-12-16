"""Link-station side: management HTTPS API (:443) and the avclient socket to Protect (:7442)."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import time
from typing import Any
from urllib.parse import quote

import aiohttp
from aiohttp import web

from .identity import State, norm_mac

LOG = logging.getLogger(__name__)
_msg_ids = itertools.count(1)


class Gateway:
    def __init__(
        self,
        state: State,
        *,
        mac: str,
        ip: str,
        controller: str,
        model_sysid: str,
        firmware: str,
        control_port: int = 7442,
        ws_path: str = "/camera/1.0/ws",
        bridge_port: int = 8571,
    ) -> None:
        self.state = state
        self.mac = norm_mac(mac)
        self.ip = ip
        self.controller = controller
        self.model_sysid = model_sysid
        self.firmware = firmware
        self.control_port = control_port
        self.ws_path = ws_path
        self.bridge_port = bridge_port
        self.boot = time.time()
        self.connected = False
        self.last_error: str | None = None
        self._wake = asyncio.Event()

    @property
    def cn(self) -> str:
        return self.mac.upper()

    # --- management API (Protect -> device) ------------------------------------
    def mgmt_app(self) -> web.Application:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._http)
        return app

    async def _http(self, request: web.Request) -> web.Response:
        path = request.path
        body: Any = None
        if request.can_read_body:
            raw = await request.read()
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
        LOG.info("mgmt %s %s from %s", request.method, path, request.remote)
        if path.endswith("/manage") and request.method == "POST" and isinstance(body, dict):
            mgmt = body.get("mgmt") or {}
            gw = self.state.gateway
            gw["token"] = mgmt.get("token")
            gw["hosts"] = mgmt.get("hosts")
            gw["console_id"] = mgmt.get("consoleId")
            gw["adopted"] = False
            self.state.save()
            LOG.info("Adoption requested by %s (hosts=%s); reconnecting with token", mgmt.get("consoleName"), mgmt.get("hosts"))
            self._wake.set()
            return web.json_response({})
        if path.endswith("/login"):
            resp = web.json_response({})
            resp.set_cookie("TOKEN", "superlink-emu", secure=True, httponly=True)
            return resp
        if path.endswith("/info") or request.method == "GET":
            return web.json_response(self.info())
        return web.json_response({})

    def info(self) -> dict[str, Any]:
        return {
            "mac": self.mac,
            "model": self.model_sysid,
            "firmware": self.firmware,
            "ip": self.ip,
            "adopted": self.state.gateway.get("adopted", False),
        }

    # --- avclient socket (device -> Protect) -------------------------------------
    def _headers(self, adopted: bool) -> dict[str, str]:
        return {
            "camera-mac": self.mac.upper(),
            "camera-ip": self.ip,
            "camera-model": self.model_sysid,
            "camera-firmware": self.firmware,
            "device-id": self.state.gateway["anon_id"],
            "adopted": "true" if adopted else "false",
        }

    async def run(self) -> None:
        ssl_ctx = self.state.client_ctx(self.cn)
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await self._connect_once(session, ssl_ctx)
                    self.last_error = None
                except asyncio.CancelledError:
                    raise
                except aiohttp.WSServerHandshakeError as exc:
                    self.last_error = f"handshake {exc.status}"
                    LOG.info(
                        "Protect rejected socket (%s) — %s",
                        exc.status,
                        "waiting for adoption" if not self.state.gateway.get("adopted") else "check fingerprint/adoption",
                    )
                except Exception as exc:  # noqa: BLE001
                    self.last_error = repr(exc)
                    LOG.warning("control socket error: %r", exc)
                self.connected = False
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=15)
                except TimeoutError:
                    pass

    async def _connect_once(self, session: aiohttp.ClientSession, ssl_ctx: Any) -> None:
        gw = self.state.gateway
        adopted = bool(gw.get("adopted"))
        token = gw.get("token")
        url = f"wss://{self.controller}:{self.control_port}{self.ws_path}"
        if token and not adopted:
            url += f"?token={quote(token)}"
        async with session.ws_connect(
            url,
            protocols=("secure_transfer",),
            headers=self._headers(adopted),
            ssl=ssl_ctx,
            heartbeat=None,
            autoping=True,
            timeout=aiohttp.ClientWSTimeout(ws_close=10),
        ) as ws:
            if token and not adopted:
                gw["adopted"] = True
                gw.pop("token", None)
                self.state.save()
                LOG.info("Adopted by Protect")
            self.connected = True
            LOG.info("Control socket connected to %s (proto=%s)", url.split("?")[0], ws.protocol)
            await self._send(ws, "ubnt_avclient_hello", self._hello(), response_expected=False)
            async for frame in ws:
                if frame.type == aiohttp.WSMsgType.TEXT:
                    await self._on_message(ws, json.loads(frame.data))
                elif frame.type == aiohttp.WSMsgType.BINARY:
                    try:
                        await self._on_message(ws, json.loads(frame.data))
                    except ValueError:
                        LOG.debug("ignoring binary frame (%d bytes)", len(frame.data))
                elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
            LOG.warning("Control socket closed (code=%s)", ws.close_code)

    def _hello(self) -> dict[str, Any]:
        uptime = int(time.time() - self.boot)
        return {
            "fwVersion": self.firmware,
            "hwrev": 1,
            "ip": self.ip,
            "uptime": uptime,
            "upSince": int(self.boot * 1000),
            "connectionHost": self.controller,
            "connectionSecurePort": self.control_port,
            "protocolVersion": 67,
            "mac": self.mac.upper(),
            "model": self.model_sysid,
        }

    async def _send(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        fn: str,
        payload: Any,
        *,
        response_expected: bool,
        in_response_to: int | str = 0,
    ) -> None:
        msg = {
            "from": "ubnt_avclient",
            "to": "UniFiVideo",
            "functionName": fn,
            "messageId": next(_msg_ids),
            "inResponseTo": in_response_to,
            "responseExpected": response_expected,
            "payload": payload,
        }
        await ws.send_str(json.dumps(msg))

    async def _on_message(self, ws: aiohttp.ClientWebSocketResponse, msg: dict[str, Any]) -> None:
        fn = msg.get("functionName", "")
        LOG.info("avclient <- %s (responseExpected=%s)", fn, msg.get("responseExpected"))
        if fn == "UpdateFirmwareRequest":
            # Protect re-sends this every ~10 min while it thinks the gateway is outdated.
            LOG.info("avclient UpdateFirmwareRequest payload (reporting %s): %s",
                     self.firmware, json.dumps(msg.get("payload"))[:2000])
        elif fn not in ("ubnt_avclient_hello", "ubnt_avclient_paramAgreement", "ubnt_avclient_timeSync"):
            LOG.debug("avclient payload %s: %s", fn, json.dumps(msg.get("payload"))[:2000])
        if not msg.get("responseExpected"):
            return
        payload: dict[str, Any] = {}
        if fn == "ubnt_avclient_paramAgreement":
            payload = {"authToken": self.state.gateway["anon_id"]}
        elif fn in ("ubnt_avclient_timeSync",):
            now = int(time.time() * 1000)
            payload = {"t1": now, "t2": now}
        await self._send(ws, fn, payload, response_expected=False, in_response_to=msg.get("messageId", 0))
