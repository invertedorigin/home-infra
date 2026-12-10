"""Persistent identity: gateway cert/key, ids, adoption token, sensor state."""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import ssl
import uuid
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

LOG = logging.getLogger(__name__)


def norm_mac(mac: str) -> str:
    m = "".join(c for c in mac.lower() if c in "0123456789abcdef")
    if len(m) != 12:
        raise ValueError(f"bad MAC: {mac!r}")
    return m


def colon_mac(mac: str) -> str:
    m = norm_mac(mac).upper()
    return ":".join(m[i : i + 2] for i in range(0, 12, 2))


def sensor_mac(name: str) -> str:
    """Deterministic locally-administered MAC for a virtual sensor."""
    h = hashlib.sha256(f"superlink-emu:{name}".encode()).digest()
    first = (h[0] | 0x02) & 0xFE
    return bytes([first]).hex() + h[1:6].hex()


class State:
    def __init__(self, state_dir: Path) -> None:
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "state.json"
        self.data: dict[str, Any] = {}
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        self.data.setdefault("gateway", {})
        self.data.setdefault("sensors", {})
        gw = self.data["gateway"]
        gw.setdefault("anon_id", str(uuid.uuid4()))
        gw.setdefault("bridge_id", str(uuid.uuid4()))
        gw.setdefault("adopted", False)
        self.save()

    @property
    def gateway(self) -> dict[str, Any]:
        return self.data["gateway"]

    def sensor(self, mac: str) -> dict[str, Any]:
        return self.data["sensors"].setdefault(mac, {})

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        os.replace(tmp, self.path)

    # --- TLS identity --------------------------------------------------------
    def ensure_cert(self, cn: str) -> tuple[Path, Path]:
        cert, key = self.dir / "device.crt", self.dir / "device.key"
        if cert.exists() and key.exists():
            return cert, key
        LOG.info("Generating device certificate CN=%s", cn)
        pk = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        now = datetime.datetime.now(datetime.timezone.utc)
        crt = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(pk.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650 * 3))
            .sign(pk, hashes.SHA256())
        )
        key.write_bytes(
            pk.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        os.chmod(key, 0o600)
        cert.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
        return cert, key

    def server_ctx(self, cn: str) -> ssl.SSLContext:
        cert, key = self.ensure_cert(cn)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def client_ctx(self, cn: str) -> ssl.SSLContext:
        cert, key = self.ensure_cert(cn)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.load_cert_chain(cert, key)
        return ctx
