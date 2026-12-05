"""Field-level encryption (AES-256-GCM, key ring with rotation) and keyed hashing (HMAC-SHA256).

Ciphertext layout: b"<kid>:" + nonce(12) + ciphertext+tag.
AAD binds the ciphertext to (retailer_id, purpose) so a value copied to another tenant
or another column fails to decrypt.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class DecryptionError(Exception):
    pass


class FieldCipher:
    def __init__(self, keyring: str) -> None:
        self._keys: dict[str, AESGCM] = {}
        self._active: str | None = None
        for part in keyring.split(","):
            kid, _, b64 = part.strip().partition(":")
            self._keys[kid] = AESGCM(base64.b64decode(b64))
            if self._active is None:
                self._active = kid
        if self._active is None:
            raise ValueError("empty keyring")

    @staticmethod
    def _aad(retailer_id: UUID, purpose: str) -> bytes:
        return f"{retailer_id}:{purpose}".encode()

    def encrypt(self, plaintext: str, *, retailer_id: UUID, purpose: str) -> bytes:
        assert self._active is not None
        nonce = secrets.token_bytes(12)
        ct = self._keys[self._active].encrypt(nonce, plaintext.encode(), self._aad(retailer_id, purpose))
        return self._active.encode() + b":" + nonce + ct

    def decrypt(self, blob: bytes, *, retailer_id: UUID, purpose: str) -> str:
        kid_b, sep, rest = bytes(blob).partition(b":")
        key = self._keys.get(kid_b.decode(errors="replace"))
        if not sep or key is None or len(rest) < 13:
            raise DecryptionError("unknown key or malformed ciphertext")
        try:
            return key.decrypt(rest[:12], rest[12:], self._aad(retailer_id, purpose)).decode()
        except Exception as exc:  # cryptography raises InvalidTag
            raise DecryptionError("ciphertext failed authentication") from exc


class Hasher:
    """Deterministic keyed hashes for lookups (phones, device ids, tokens, OTP codes)."""

    def __init__(self, pepper: str) -> None:
        self._pepper = pepper.encode()

    def digest(self, purpose: str, value: str) -> bytes:
        return hmac.new(self._pepper, f"{purpose}\x00{value}".encode(), hashlib.sha256).digest()

    def phone(self, retailer_id: UUID, e164: str) -> bytes:
        # Retailer-scoped: the same phone at two retailers is unlinkable.
        return self.digest(f"phone:{retailer_id}", e164)

    def device(self, retailer_id: UUID, device_id: str) -> bytes:
        return self.digest(f"device:{retailer_id}", device_id)

    def token(self, token: str) -> bytes:
        return self.digest("token", token)

    def otp(self, challenge_id: UUID, code: str) -> bytes:
        return self.digest(f"otp:{challenge_id}", code)

    def ip(self, ip: str) -> bytes:
        return self.digest("ip", ip)


def constant_time_equals(a: bytes, b: bytes) -> bool:
    return hmac.compare_digest(a, b)


def random_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)
