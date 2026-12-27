"""IPv6 addresses made from a key: the plain method of RFC 3972 (CGA).

Only the key, a random modifier, the network's prefix and a collision count go into the address. No signature and
no blockchain transaction is part of it, on purpose: see "Keep the address plain" in the README before changing that.
The network sets the first 64 bits; the last 64 come from here. When the prefix changes, call `make` again with the
same modifier.
"""
import hashlib
import ipaddress
import os

SEC = 1  # RFC 3972 security level: 16 extra zero bits to find once per key, checked by every verifier


def _hash2_ok(modifier: bytes, key_der: bytes, sec: int) -> bool:
    return hashlib.sha1(modifier + b"\0" * 9 + key_der).digest()[:2 * sec] == b"\0" * (2 * sec)


def _interface_id(modifier: bytes, prefix: bytes, collisions: int, key_der: bytes, sec: int) -> bytes:
    head = bytearray(hashlib.sha1(modifier + prefix + bytes([collisions]) + key_der).digest()[:8])
    head[0] = (head[0] & 0x1C) | (sec << 5)  # the security level in the top three bits; bits u and g are zero
    return bytes(head)


def find_modifier(key_der: bytes, sec: int = SEC, start: bytes | None = None) -> bytes:
    """Done once per key. About 65,000 hashes at level 1."""
    number = int.from_bytes(start or os.urandom(16), "big")
    while not _hash2_ok(number.to_bytes(16, "big"), key_der, sec):
        number = (number + 1) % (1 << 128)
    return number.to_bytes(16, "big")


def make(prefix: str, modifier: bytes, key_der: bytes, collisions: int = 0, sec: int = SEC) -> str:
    """The sensor's address in a /64 network such as 2001:db8:1:2::/64."""
    network = ipaddress.IPv6Network(prefix)
    if network.prefixlen != 64:
        raise ValueError("a key-based address needs a /64 network")
    if collisions not in (0, 1, 2):
        raise ValueError("RFC 3972 allows at most two collisions")
    front = network.network_address.packed[:8]
    return str(ipaddress.IPv6Address(front + _interface_id(modifier, front, collisions, key_der, sec)))


def check(address: str, modifier: bytes, key_der: bytes, collisions: int = 0, min_sec: int = SEC) -> bool:
    """RFC 3972, section 5: does this address belong to this key?"""
    place = ipaddress.IPv6Address(address)
    if str(place) != address or place.scope_id:  # one way to write an address
        return False
    packed = place.packed
    sec = packed[8] >> 5
    return (sec >= min_sec and collisions in (0, 1, 2) and len(modifier) == 16
            and _interface_id(modifier, packed[:8], collisions, key_der, sec) == packed[8:]
            and _hash2_ok(modifier, key_der, sec))
