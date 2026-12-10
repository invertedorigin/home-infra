"""LoRa bridge <-> Protect session handshake (Protect 7.4.x).

Protect: bridgeInfoGet -> keyExchange(ctl X25519 pub) -> authorize(clientID, secret).
Session key K = BLAKE2b-256(X25519(shared) || ctl_pub || bridge_pub || salt), where
salt = kdf(hex(bridge_id + link_station_anonymous_id), BRIDGE_SALT, 1).
Since 7.4 Protect requires the authorize response to carry
secretbox(sha256(bridge server cert DER), nonce+1, K).
"""

from __future__ import annotations

import base64
import hashlib

import nacl.secret
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

BRIDGE_SALT = bytes([
    231, 87, 191, 168, 18, 83, 204, 151, 136, 186, 159, 118, 133, 241, 28, 61,
    148, 86, 227, 40, 224, 20, 217, 86, 190, 237, 121, 98, 51, 4, 170, 122,
    193, 18, 217, 233, 18, 46, 21, 23, 32, 215, 243, 127, 137, 33, 2, 103,
    249, 245, 93, 113, 63, 50, 70, 191, 234, 221, 233, 179, 6, 176, 144, 110,
])
HANDSHAKE_NONCE = bytes(20) + b"UBNU"


def next_nonce(nonce: bytes) -> bytes:
    n = int.from_bytes(nonce[16:24], "big") + 1
    return nonce[:16] + n.to_bytes(8, "big")


AUTHORIZE_RESPONSE_NONCE = next_nonce(HANDSHAKE_NONCE)


def salt_kdf(data: bytes, salt: bytes, rounds: int = 1) -> bytes:
    """Port of Protect's obfuscated module 999558 (verified against it in node)."""
    mask = 0xFFFFFFFF
    c, n = 5381, len(data)
    out = [131] * 32
    p, m = salt[: len(salt) // 2], salt[len(salt) // 2 :]
    for b in data:
        c = ((c << 5) + c + b) & mask
    c = (c + n) & mask
    while rounds > 0:
        rounds -= 1
        for i in range(max(n, 32)):
            c = ((c << 5) + c + data[i % n]) & mask
            for k in range(4):
                fk = (c >> (8 * k)) & 0xFF
                idx = (i + k) % 32
                out[idx] = (out[idx] + p[fk % len(p)] + m[fk % len(m)] + fk) & 0xFF
    return bytes(out)


def session_key(shared: bytes, ctl_pub: bytes, bridge_pub: bytes, bridge_id: str, anon_id: str) -> bytes:
    salt = salt_kdf(bytes.fromhex((bridge_id + anon_id).replace("-", "")), BRIDGE_SALT, 1)
    return hashlib.blake2b(shared + ctl_pub + bridge_pub + salt, digest_size=32).digest()


class BridgeHandshake:
    def __init__(self, bridge_id: str, anon_id: str, server_cert_der: bytes) -> None:
        self.bridge_id = bridge_id
        self.anon_id = anon_id
        self.cert_der = server_cert_der
        self._priv: X25519PrivateKey | None = None
        self.key: bytes | None = None

    def key_exchange(self, ctl_pub_hex: str) -> str:
        self._priv = X25519PrivateKey.generate()
        ctl_pub = bytes.fromhex(ctl_pub_hex)
        bridge_pub = self._priv.public_key().public_bytes_raw()
        shared = self._priv.exchange(X25519PublicKey.from_public_bytes(ctl_pub))
        self.key = session_key(shared, ctl_pub, bridge_pub, self.bridge_id, self.anon_id)
        return bridge_pub.hex()

    def authorize_secret(self) -> str:
        if self.key is None:
            raise RuntimeError("authorize before keyExchange")
        box = nacl.secret.SecretBox(self.key)
        sealed = box.encrypt(hashlib.sha256(self.cert_der).digest(), AUTHORIZE_RESPONSE_NONCE)
        return base64.b64encode(sealed.ciphertext).decode()

    def check_client_secret(self, secret_b64: str) -> bool:
        """Optional: open Protect's secret (sha256 of its client cert); True if it decrypts."""
        if self.key is None or not secret_b64:
            return False
        try:
            nacl.secret.SecretBox(self.key).decrypt(base64.b64decode(secret_b64), HANDSHAKE_NONCE)
            return True
        except Exception:  # noqa: BLE001
            return False
