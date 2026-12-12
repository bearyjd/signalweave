"""Synthetic wireless identifiers. Values come from ranges that cannot name a real subscriber or
device: locally administered MACs, test network 001-01, IMEIs with the 00 test prefix."""
from __future__ import annotations

import random


def mac_randomised(rng: random.Random) -> str:
    """Locally administered, unicast: what OS address randomisation produces (46 random bits)."""
    first = (rng.getrandbits(6) << 2) | 0b10
    return ":".join(f"{b:02x}" for b in [first, *(rng.getrandbits(8) for _ in range(5))])


def is_locally_administered(mac: str) -> bool:
    return bool(int(mac.split(":")[0], 16) & 0b10)


BLE_TYPES = {0b11: "random_static", 0b01: "resolvable_private", 0b00: "non_resolvable_private"}


def ble_random(rng: random.Random, kind: str) -> str:
    top = next(k for k, v in BLE_TYPES.items() if v == kind)
    first = (top << 6) | rng.getrandbits(6)
    return ":".join(f"{b:02x}" for b in [first, *(rng.getrandbits(8) for _ in range(5))])


def ble_type(address: str) -> str:
    """Sub-type of a *random* BLE address, from its two most significant bits."""
    return BLE_TYPES.get(int(address.split(":")[0], 16) >> 6, "reserved")


def tpms_id(rng: random.Random) -> str:
    return f"{rng.getrandbits(32):08x}"


def imsi(rng: random.Random) -> str:
    return "00101" + "".join(str(rng.randrange(10)) for _ in range(10))


def luhn_digit(body: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch) * (2 if i % 2 == 0 else 1)
        total += d - 9 if d > 9 else d
    return str(-total % 10)


def imei(rng: random.Random) -> str:
    body = "00" + "".join(str(rng.randrange(10)) for _ in range(12))
    return body + luhn_digit(body)
