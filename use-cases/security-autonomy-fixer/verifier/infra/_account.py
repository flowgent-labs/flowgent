"""Independent RFC 6238 proof for the isolated acceptance account."""

import base64
import hashlib
import hmac
import struct
import time


def totp(secret: str, counter: int | None = None) -> str:
    counter = int(time.time()) // 30 if counter is None else counter
    key = base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 15
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def next_totp(secret: str, after: int) -> tuple[int, str]:
    counter = max(int(time.time()) // 30, after + 1)
    while counter > int(time.time()) // 30 + 1:
        time.sleep(0.2)
    return counter, totp(secret, counter)
