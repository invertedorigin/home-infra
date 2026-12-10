"""UCP4 two-record framing used by UniFi Protect device sockets.

Each WebSocket message holds two records: a JSON header (type 1) and a body (type 2).
Record header: type(1) format(1) flags(1) reserved(1) length(uint32 BE).
Format 1 = JSON, 2 = string, 3 = buffer. Flag bit 0 = zlib-compressed.
"""

from __future__ import annotations

import json
import struct
import time
import uuid
import zlib
from typing import Any

_HDR = struct.Struct(">BBBBI")
MAX_RECORD = 4 * 1024 * 1024


class UCP4Error(ValueError):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def _record(rec_type: int, obj: Any) -> bytes:
    raw = json.dumps(obj if obj is not None else {}, separators=(",", ":")).encode()
    return _HDR.pack(rec_type, 1, 0, 0, len(raw)) + raw


def encode(header: dict[str, Any], body: Any) -> bytes:
    return _record(1, header) + _record(2, body)


def decode(data: bytes) -> tuple[dict[str, Any], Any]:
    off = 0
    out: list[Any] = []
    for expected in (1, 2):
        if off + _HDR.size > len(data):
            raise UCP4Error("truncated record header")
        rtype, fmt, flags, _res, ln = _HDR.unpack_from(data, off)
        off += _HDR.size
        if rtype != expected:
            raise UCP4Error(f"expected record {expected}, got {rtype}")
        if ln > MAX_RECORD or off + ln > len(data):
            raise UCP4Error("truncated or oversized record")
        raw = data[off : off + ln]
        off += ln
        if flags & 1:
            raw = zlib.decompress(raw)
        if fmt == 1:
            out.append(json.loads(raw) if raw else {})
        elif fmt == 2:
            out.append({"text": raw.decode()})
        elif fmt == 3:
            out.append({"data": raw})
        else:
            raise UCP4Error(f"unknown record format {fmt}")
    return out[0], out[1]


def request(action: str, body: dict[str, Any] | None = None) -> tuple[str, bytes]:
    rid = str(uuid.uuid4())
    return rid, encode({"id": rid, "type": "request", "action": action, "timestamp": now_ms()}, body or {})


def response(rid: str, body: dict[str, Any] | None = None, error: str = "", error_code: int = 0) -> bytes:
    return encode(
        {"id": rid, "type": "response", "timestamp": now_ms(), "error": error, "errorCode": error_code},
        body or {},
    )


def event(name: str, body: dict[str, Any]) -> bytes:
    return encode({"id": str(uuid.uuid4()), "name": name, "timestamp": now_ms(), "type": "event"}, body)
