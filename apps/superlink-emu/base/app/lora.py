"""SuperLink LoRa application layer, as decoded by UniFi Protect 7.3.74.

Messages are: messageId(1) messageTag(1) payload. The bridge forwards these as hex
in `sendMessage` (controller -> device) and `messageReceived` (device -> controller).
"""

from __future__ import annotations

import enum
import os
import struct
import time
from dataclasses import dataclass, field

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey


class Msg(enum.IntEnum):
    REQUEST_STATUS_RESPONSE = 1
    ADOPT_REQUEST = 2
    ADOPT_RESPONSE = 3
    PING_REQUEST = 4
    PING_RESPONSE = 5
    REBOOT = 6
    FACTORY_RESET = 7
    LOCATE = 8
    DEVICE_INFO_REQUEST = 9
    DEVICE_INFO_REPORT = 10
    PROPERTY_REQUEST = 11
    PROPERTY_REPORT = 12
    PROPERTY_SET = 14
    FIRMWARE_UPDATE_START = 15
    FIRMWARE_CHUNK_REQUEST = 16
    FIRMWARE_CHUNK_RESPONSE = 17
    SET_LORA_SF_REQUEST = 18


class Prop(enum.IntEnum):
    UPTIME = 1
    SIGNAL = 2
    BATTERY = 3
    REPORT_INTERVAL = 13
    ENTRY_DETECTED = 15
    ENTRY_CONFIG = 16
    FIRMWARE_VERSION = 17
    TAMPER_DETECTED = 20
    TAMPER_CONFIG = 21
    TAMPER_CLEAR = 22
    LED_FEEDBACK_CONFIG = 32


# USL-Entry-US (platform st50h). Protect maps discovery `ssid` to model by this sysId.
USL_ENTRY_US_SYSID = 44692

# (propertyId, channelCount, valueSize) advertised in DEVICE_INFO_REPORT.
ENTRY_PROPERTIES: list[tuple[int, int, int]] = [
    (Prop.UPTIME, 1, 4),
    (Prop.BATTERY, 1, 4),
    (Prop.REPORT_INTERVAL, 1, 2),
    (Prop.ENTRY_DETECTED, 1, 1),
    (Prop.ENTRY_CONFIG, 1, 1),
    (Prop.FIRMWARE_VERSION, 1, 10),
    (Prop.TAMPER_DETECTED, 1, 1),
    (Prop.TAMPER_CONFIG, 1, 1),
    (Prop.TAMPER_CLEAR, 1, 1),
    (Prop.LED_FEEDBACK_CONFIG, 1, 1),
]
PROP_SIZES = {p: size for p, _ch, size in ENTRY_PROPERTIES}

SUPPORTED_MESSAGES = [
    Msg.REQUEST_STATUS_RESPONSE, Msg.ADOPT_REQUEST, Msg.ADOPT_RESPONSE, Msg.PING_REQUEST,
    Msg.PING_RESPONSE, Msg.REBOOT, Msg.FACTORY_RESET, Msg.LOCATE, Msg.DEVICE_INFO_REQUEST,
    Msg.DEVICE_INFO_REPORT, Msg.PROPERTY_REQUEST, Msg.PROPERTY_REPORT, Msg.PROPERTY_SET,
]

# Report the current USL-Entry release (fw-update.ui.com, ST50H): Protect "reverts"
# devices that claim a version newer than the latest release.
FW_VERSION = (1, 2, 0)
FW_BUILD = 0x00000000


def x25519_pub() -> bytes:
    return X25519PrivateKey.generate().public_key().public_bytes_raw()


def header(msg: int, tag: int) -> bytes:
    return bytes([msg & 0xFF, tag & 0xFF])


def encode_properties(props: list[tuple[int, int, bytes]]) -> bytes:
    out = bytearray()
    for pid, ch, value in props:
        size = PROP_SIZES.get(pid, 0)
        out += bytes([pid, ch])
        if size == 0:
            out += bytes([len(value)])
        elif len(value) != size:
            raise ValueError(f"property {pid}: expected {size} bytes, got {len(value)}")
        out += value
    return bytes(out)


def decode_properties(payload: bytes) -> list[tuple[int, int, bytes]]:
    props, i = [], 0
    while i + 2 <= len(payload):
        pid, ch = payload[i], payload[i + 1]
        i += 2
        size = PROP_SIZES.get(pid)
        if size is None:
            break  # unknown property: same behaviour as Protect (stop parsing)
        if size == 0:
            size = payload[i]
            i += 1
        props.append((pid, ch, payload[i : i + size]))
        i += size
    return props


@dataclass
class EntrySensor:
    """A virtual USL-Entry door/window sensor."""

    name: str
    mac: str  # 12 lowercase hex chars
    anon_id: bytes = field(default_factory=lambda: os.urandom(16))
    adopted: bool = False
    network_id: int | None = None
    is_open: bool = False
    battery_pct: int = 100
    tamper_enabled: bool = True
    led_feedback: bool = False
    entry_enabled: bool = True
    report_interval: int = 300
    boot_time: float = field(default_factory=time.time)

    # --- property values -------------------------------------------------
    def prop_value(self, pid: int) -> bytes | None:
        if pid == Prop.UPTIME:
            return struct.pack(">I", int(time.time() - self.boot_time))
        if pid == Prop.BATTERY:
            pct = max(0, min(100, int(self.battery_pct)))
            flags = 1 if pct < 15 else 0
            return struct.pack(">BHB", pct, 3000, flags)
        if pid == Prop.REPORT_INTERVAL:
            return struct.pack(">H", self.report_interval)
        if pid == Prop.ENTRY_DETECTED:
            return bytes([1 if self.is_open else 0])
        if pid == Prop.ENTRY_CONFIG:
            return bytes([1 if self.entry_enabled else 0])
        if pid == Prop.FIRMWARE_VERSION:
            return struct.pack(">HHHI", *FW_VERSION, FW_BUILD)
        if pid == Prop.TAMPER_DETECTED:
            return b"\x00"
        if pid == Prop.TAMPER_CONFIG:
            return bytes([1 if self.tamper_enabled else 0])
        if pid == Prop.TAMPER_CLEAR:
            return b"\x00"
        if pid == Prop.LED_FEEDBACK_CONFIG:
            return bytes([1 if self.led_feedback else 0])
        return None

    def apply_set(self, pid: int, value: bytes) -> None:
        if not value:
            return
        if pid == Prop.TAMPER_CONFIG:
            self.tamper_enabled = bool(value[0] & 1)
        elif pid == Prop.LED_FEEDBACK_CONFIG:
            self.led_feedback = bool(value[0] & 1)
        elif pid == Prop.ENTRY_CONFIG:
            self.entry_enabled = bool(value[0] & 1)
        elif pid == Prop.REPORT_INTERVAL and len(value) == 2:
            self.report_interval = struct.unpack(">H", value)[0]

    # --- reports -----------------------------------------------------------
    def device_info_report(self, tag: int) -> bytes:
        body = struct.pack(">HHHHI", USL_ENTRY_US_SYSID, *FW_VERSION, FW_BUILD)
        body += bytes([1]) + self.anon_id
        body += bytes([len(SUPPORTED_MESSAGES)]) + bytes(int(m) for m in SUPPORTED_MESSAGES)
        body += bytes([len(ENTRY_PROPERTIES)])
        for pid, ch, size in ENTRY_PROPERTIES:
            body += bytes([int(pid), ch, size])
        return header(Msg.DEVICE_INFO_REPORT, tag) + body

    def property_report(self, pids: list[int], tag: int = 0) -> bytes:
        props = []
        for pid in pids:
            value = self.prop_value(pid)
            if value is not None:
                props.append((pid, 0, value))
        return header(Msg.PROPERTY_REPORT, tag) + encode_properties(props)

    def heartbeat(self) -> bytes:
        return self.property_report(
            [Prop.UPTIME, Prop.BATTERY, Prop.ENTRY_DETECTED, Prop.TAMPER_DETECTED]
        )

    def door_report(self) -> bytes:
        return self.property_report([Prop.ENTRY_DETECTED])

    # --- request handling --------------------------------------------------
    def handle(self, data: bytes) -> list[bytes]:
        """Handle one controller->device message; return device->controller replies."""
        if len(data) < 2:
            return []
        msg, tag, payload = data[0], data[1], data[2:]
        status = lambda code: [header(Msg.REQUEST_STATUS_RESPONSE, tag) + bytes([code])]  # noqa: E731

        if msg == Msg.ADOPT_REQUEST:
            if len(payload) >= 68:
                self.network_id = struct.unpack(">I", payload[64:68])[0]
            self.adopted = True
            return [header(Msg.ADOPT_RESPONSE, tag) + x25519_pub() + x25519_pub()]
        if msg == Msg.DEVICE_INFO_REQUEST:
            return [self.device_info_report(tag)]
        if msg == Msg.PROPERTY_REQUEST:
            return [self.property_report(list(payload), tag)]
        if msg == Msg.PROPERTY_SET:
            props = decode_properties(payload)
            for pid, _ch, value in props:
                self.apply_set(pid, value)
            return [self.property_report([p for p, _c, _v in props], tag)]
        if msg == Msg.PING_REQUEST:
            return [header(Msg.PING_RESPONSE, tag) + payload]
        if msg == Msg.FACTORY_RESET:
            self.adopted = False
            self.network_id = None
            return status(0)
        if msg in (Msg.REBOOT, Msg.LOCATE, Msg.SET_LORA_SF_REQUEST):
            if msg == Msg.REBOOT:
                self.boot_time = time.time()
            return status(0)
        return status(1)
