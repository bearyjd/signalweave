"""The opaque text that lets a browser ask for the next page of the event history.

It carries arrival numbers of the event table. Those count every stored event, so shown in the open they would tell a
viewer how many operator-only events lie between two pages. It is therefore encrypted as well as authenticated, always
has the same length, and works only for the role and the filters it was made for. The key lives in this process:
after a restart a list has to be loaded again. Standard library only: a keystream and a tag, both HMAC-SHA256.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import struct
from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as NotBase64

from signalweave_core.history import Position

_FORM = struct.Struct(">qqq27s")  # low, high, row (-1: none), and the fixed-width event time (empty: none)
_NONCE, _TAG = 16, 32


class BadCursor(ValueError):
    """Not made by this process, or made for another role or other filters."""


class Cursors:
    def __init__(self) -> None:
        self._crypt, self._sign = secrets.token_bytes(32), secrets.token_bytes(32)

    def _mask(self, nonce: bytes, data: bytes) -> bytes:
        stream = b"".join(hmac.digest(self._crypt, nonce + bytes([i]), hashlib.sha256)
                          for i in range(-(-len(data) // 32)))
        return bytes(a ^ b for a, b in zip(data, stream, strict=False))

    def _tag(self, nonce: bytes, sealed: bytes, context: str) -> bytes:
        return hmac.digest(self._sign, nonce + sealed + context.encode(), hashlib.sha256)  # both have a fixed length

    def seal(self, at: Position, context: str) -> str:
        """`context`: everything the list depends on; `open` refuses the cursor for any other."""
        plain = _FORM.pack(at.low, -1 if at.high is None else at.high, -1 if at.row is None else at.row,
                           (at.ts or "").encode())
        nonce = secrets.token_bytes(_NONCE)
        sealed = self._mask(nonce, plain)
        return urlsafe_b64encode(nonce + sealed + self._tag(nonce, sealed, context)).decode().rstrip("=")

    def open(self, token: str, context: str) -> Position:
        try:
            raw = urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except (NotBase64, ValueError):
            raise BadCursor from None
        nonce, sealed, tag = raw[:_NONCE], raw[_NONCE:-_TAG], raw[-_TAG:]
        if len(raw) != _NONCE + _FORM.size + _TAG or not hmac.compare_digest(tag, self._tag(nonce, sealed, context)):
            raise BadCursor
        low, high, row, ts = _FORM.unpack(self._mask(nonce, sealed))
        text = ts.rstrip(b"\0").decode()
        return Position(low, None if high < 0 else high, text or None, None if row < 0 else row)
