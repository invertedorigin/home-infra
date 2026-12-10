"""superlink-emu: a virtual UniFi SuperLink gateway with Home Assistant-fed entry sensors."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
from pathlib import Path
from typing import Any

from aiohttp import web

from .bridge import Bridge
from .gateway import Gateway
from .homeassistant import OPEN_STATES, HAFeed
from .identity import State, colon_mac, norm_mac, sensor_mac
from .lora import EntrySensor

LOG = logging.getLogger("superlink_emu")


def detect_ip(controller: str) -> str:
    """Source IP used to reach the controller (the macvlan address in-cluster)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((controller, 7442))
        return s.getsockname()[0]
    finally:
        s.close()


def load_sensors(cfg: dict[str, Any], state: State) -> dict[str, EntrySensor]:
    sensors: dict[str, EntrySensor] = {}
    for sc in cfg.get("sensors", []):
        mac = norm_mac(sc["mac"]) if sc.get("mac") else sensor_mac(sc["name"])
        st = state.sensor(mac)
        st.setdefault("name", sc["name"])
        if "anon_id" not in st:
            st["anon_id"] = os.urandom(16).hex()
        s = EntrySensor(
            name=sc["name"],
            mac=mac,
            anon_id=bytes.fromhex(st["anon_id"]),
            adopted=bool(st.get("adopted", False)),
            network_id=st.get("network_id"),
            tamper_enabled=st.get("tamper_enabled", True),
            led_feedback=st.get("led_feedback", False),
        )
        s.door_entity = sc.get("door")  # type: ignore[attr-defined]
        s.battery_entity = sc.get("battery")  # type: ignore[attr-defined]
        sensors[mac] = s
    state.save()
    return sensors


def persist(state: State, s: EntrySensor) -> None:
    st = state.sensor(s.mac)
    st.update(
        adopted=s.adopted,
        network_id=s.network_id,
        tamper_enabled=s.tamper_enabled,
        led_feedback=s.led_feedback,
    )
    state.save()


async def main_async(args: argparse.Namespace) -> None:
    cfg = json.loads(Path(args.config).read_text())
    gcfg = cfg["gateway"]
    state = State(Path(args.state_dir))
    controller = gcfg["controller"]
    ip = gcfg.get("ip") or detect_ip(controller)
    sensors = load_sensors(cfg, state)

    gateway = Gateway(
        state,
        mac=gcfg["mac"],
        ip=ip,
        controller=controller,
        model_sysid=gcfg.get("model_sysid", "0xaeaa"),
        firmware=gcfg.get("firmware", "1.11.0"),
        control_port=int(gcfg.get("control_port", 7442)),
        ws_path=gcfg.get("ws_path", "/camera/1.0/ws"),
    )
    cert_path, _ = state.ensure_cert(gateway.cn)
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding
    cert_der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(Encoding.DER)
    bridge = Bridge(state, sensors, cert_der, beacon_s=float(cfg.get("beacon_seconds", 60)))
    bridge.on_sensor_changed = lambda s: persist(state, s)

    LOG.info(
        "Gateway %s (%s) at %s -> Protect %s; %d virtual sensors",
        colon_mac(gateway.mac), gateway.model_sysid, ip, controller, len(sensors),
    )
    for s in sensors.values():
        LOG.info("  sensor %-20s mac=%s door=%s adopted=%s", s.name, colon_mac(s.mac), s.door_entity, s.adopted)  # type: ignore[attr-defined]

    # --- servers -------------------------------------------------------------
    runners: list[web.AppRunner] = []

    async def serve(app: web.Application, host: str, port: int, ssl_ctx: Any = None) -> None:
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, host, port, ssl_context=ssl_ctx).start()
        runners.append(runner)
        LOG.info("listening on %s:%d%s", host, port, " (tls)" if ssl_ctx else "")

    server_ctx = state.server_ctx(gateway.cn)
    await serve(gateway.mgmt_app(), args.bind, int(gcfg.get("mgmt_port", 443)), server_ctx)

    bridge_app = web.Application()
    bridge_app.router.add_get("/{tail:.*}", bridge.handle_ws)
    await serve(bridge_app, args.bind, int(gcfg.get("bridge_port", 8571)), server_ctx)

    # Loopback debug API: status + manual open/close for testing without HA.
    async def set_door(s: EntrySensor, is_open: bool) -> None:
        if s.is_open == is_open:
            return
        s.is_open = is_open
        LOG.info("%s is now %s", s.name, "OPEN" if is_open else "closed")
        if s.adopted:
            await bridge.device_message(s, s.door_report())

    async def status(_req: web.Request) -> web.Response:
        return web.json_response(
            {
                "gateway": {**gateway.info(), "control_connected": gateway.connected, "last_error": gateway.last_error},
                "bridge": {"connected": bridge.connected, "added": sorted(colon_mac(m) for m in bridge.added)},
                "homeassistant": {"connected": ha.connected if ha else None},
                "sensors": [
                    {"name": s.name, "mac": colon_mac(s.mac), "adopted": s.adopted, "open": s.is_open,
                     "battery": s.battery_pct, "door_entity": s.door_entity}  # type: ignore[attr-defined]
                    for s in sensors.values()
                ],
            }
        )

    async def debug_door(req: web.Request) -> web.Response:
        mac = norm_mac(req.match_info["mac"])
        s = sensors.get(mac)
        if s is None:
            raise web.HTTPNotFound()
        await set_door(s, req.match_info["state"] == "open")
        return web.json_response({"ok": True})

    dbg = web.Application()
    dbg.router.add_get("/status", status)
    dbg.router.add_post("/sensors/{mac}/{state:open|closed}", debug_door)
    await serve(dbg, "127.0.0.1", int(cfg.get("debug_port", 8099)))

    # --- Home Assistant ------------------------------------------------------
    ha: HAFeed | None = None
    ha_cfg = cfg.get("homeassistant") or {}
    token = os.environ.get(ha_cfg.get("token_env", "HA_TOKEN"), "")
    if ha_cfg.get("url") and token:
        watch = {}
        for s in sensors.values():
            if s.door_entity:  # type: ignore[attr-defined]
                async def on_door(state: str, s: EntrySensor = s) -> None:
                    await set_door(s, state in OPEN_STATES)
                watch[s.door_entity] = on_door  # type: ignore[attr-defined]
            if s.battery_entity:  # type: ignore[attr-defined]
                async def on_batt(state: str, s: EntrySensor = s) -> None:
                    try:
                        s.battery_pct = int(float(state))
                    except ValueError:
                        pass
                watch[s.battery_entity] = on_batt  # type: ignore[attr-defined]
        ha = HAFeed(ha_cfg["url"], token, watch)
    else:
        LOG.warning("Home Assistant feed disabled (no url or token); use the debug API to drive sensors")

    tasks = [asyncio.create_task(gateway.run(), name="gateway")]
    if ha:
        tasks.append(asyncio.create_task(ha.run(), name="homeassistant"))
    try:
        await asyncio.gather(*tasks)
    finally:
        for r in runners:
            await r.cleanup()


def main() -> None:
    p = argparse.ArgumentParser(prog="superlink-emu")
    p.add_argument("--config", default=os.environ.get("SUPERLINK_CONFIG", "/etc/superlink-emu/config.json"))
    p.add_argument("--state-dir", default=os.environ.get("SUPERLINK_STATE_DIR", "/data"))
    p.add_argument("--bind", default=os.environ.get("SUPERLINK_BIND", "0.0.0.0"))
    p.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = p.parse_args()
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
