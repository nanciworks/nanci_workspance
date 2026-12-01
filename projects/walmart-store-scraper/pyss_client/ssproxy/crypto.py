"""Legacy Shadowsocks AES-256-CFB stream primitives."""

from __future__ import annotations

import hashlib
from typing import Final

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes


KEY_LENGTH: Final = 32
IV_LENGTH: Final = AES.block_size


def derive_key(password: str) -> bytes:
    """Derive a legacy Shadowsocks key using OpenSSL EVP_BytesToKey semantics."""
    if not password:
        raise ValueError("password must not be empty")

    password_bytes = password.encode("utf-8")
    derived = bytearray()
    previous = b""
    while len(derived) < KEY_LENGTH:
        previous = hashlib.md5(previous + password_bytes).digest()
        derived.extend(previous)
    return bytes(derived[:KEY_LENGTH])


class StreamEncryptor:
    """Maintain encryption state for one outbound TCP connection."""

    def __init__(self, password: str, *, iv: bytes | None = None) -> None:
        self.iv = iv if iv is not None else get_random_bytes(IV_LENGTH)
        if len(self.iv) != IV_LENGTH:
            raise ValueError(f"iv must be exactly {IV_LENGTH} bytes")
        self._cipher = AES.new(
            derive_key(password),
            AES.MODE_CFB,
            iv=self.iv,
            segment_size=128,
        )

    def encrypt(self, data: bytes) -> bytes:
        return self._cipher.encrypt(data)


class StreamDecryptor:
    """Maintain decryption state for one inbound TCP connection."""

    def __init__(self, password: str, iv: bytes) -> None:
        if len(iv) != IV_LENGTH:
            raise ValueError(f"iv must be exactly {IV_LENGTH} bytes")
        self._cipher = AES.new(
            derive_key(password),
            AES.MODE_CFB,
            iv=iv,
            segment_size=128,
        )

    def decrypt(self, data: bytes) -> bytes:
        return self._cipher.decrypt(data)
