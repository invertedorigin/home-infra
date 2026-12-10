"""Home Assistant websocket feed -> virtual sensor state."""

from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

import aiohttp

LOG = logging.getLogger(__name__)

OPEN_STATES = {"on", "open"}


class HAFeed:
    def __init__(
        self,
        url: str,
        token: str,
        watch: dict[str, Callable[[str], Awaitable[None]]],
    ) -> None:
        self.url = url
        self.token = token
        self.watch = watch  # entity_id -> async callback(state)
        self.connected = False

    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    await self._run_once(session)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("Home Assistant feed error: %r", exc)
                self.connected = False
                await asyncio.sleep(10)

    async def _dispatch(self, entity_id: str, state: str | None) -> None:
        cb = self.watch.get(entity_id)
        if cb is None or state is None or state in ("unavailable", "unknown"):
            return
        try:
            await cb(state)
        except Exception:  # noqa: BLE001
            LOG.exception("callback for %s failed", entity_id)

    async def _run_once(self, session: aiohttp.ClientSession) -> None:
        async with session.ws_connect(self.url, heartbeat=30) as ws:
            hello = await ws.receive_json()
            if hello.get("type") != "auth_required":
                raise RuntimeError(f"unexpected HA hello: {hello}")
            await ws.send_json({"type": "auth", "access_token": self.token})
            auth = await ws.receive_json()
            if auth.get("type") != "auth_ok":
                raise RuntimeError(f"HA auth failed: {auth.get('type')}")
            await ws.send_json({"id": 1, "type": "get_states"})
            await ws.send_json({"id": 2, "type": "subscribe_events", "event_type": "state_changed"})
            self.connected = True
            LOG.info("Home Assistant connected; watching %d entities", len(self.watch))
            async for frame in ws:
                if frame.type != aiohttp.WSMsgType.TEXT:
                    continue
                msg = frame.json()
                if msg.get("id") == 1 and msg.get("type") == "result":
                    for st in msg.get("result") or []:
                        await self._dispatch(st.get("entity_id"), st.get("state"))
                elif msg.get("type") == "event":
                    data = (msg.get("event") or {}).get("data") or {}
                    new = data.get("new_state") or {}
                    await self._dispatch(data.get("entity_id"), new.get("state"))
